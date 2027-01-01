FROM openresty/openresty:1.31.9.1-2-alpine@sha256:604c8c67ac5531f564c4ad282a8c3bb137c5a5ecb6caefb6e4354fae9d96b637 AS brotli-builder

ARG NGX_BROTLI_COMMIT=a71f9312c2deb28875acc7bacfdd5695a111aa53
ARG MODSECURITY_COMMIT=1925753989ccce977cdaae417b55c9726c7cf02c
RUN apk add --no-cache autoconf automake build-base cmake curl curl-dev git libtool linux-headers lmdb-dev libxml2-dev openssl-dev pcre-dev pcre2-dev perl yajl-dev zlib-dev
RUN git clone https://github.com/google/ngx_brotli.git /tmp/ngx_brotli \
    && git -C /tmp/ngx_brotli checkout "${NGX_BROTLI_COMMIT}" \
    && git -C /tmp/ngx_brotli submodule update --init --recursive \
    && cmake -S /tmp/ngx_brotli/deps/brotli -B /tmp/ngx_brotli/deps/brotli/out -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
    && cmake --build /tmp/ngx_brotli/deps/brotli/out --config Release --target brotlienc
RUN git clone https://github.com/owasp-modsecurity/ModSecurity.git /tmp/ModSecurity \
    && git -C /tmp/ModSecurity checkout "${MODSECURITY_COMMIT}" \
    && git -C /tmp/ModSecurity submodule update --init --depth 1 others/libinjection \
    && git -C /tmp/ModSecurity submodule update --init --recursive --depth 1 others/mbedtls \
    && sed -i '1i#ifdef __cplusplus\n#include <cstdint>\n#endif' /tmp/ModSecurity/headers/modsecurity/collection/collection.h \
    && cd /tmp/ModSecurity \
    && ./build.sh \
    && ./configure --disable-doxygen-doc --disable-examples \
    && make -j2 \
    && make install

FROM brotli-builder AS module-builder
ARG MODSECURITY_NGINX_COMMIT=3f4b57df10ce43b1f1c722141f7621dc64838be8
ARG OWASP_CRS_COMMIT=e03a4f6dabc7a30ebd8c52c97d28a154f590a48f
ARG OPENRESTY_SHA256=71d49935bdc186dafc1f4b0a8ba44dba1bf4abc8ca52d4621f2039ec8fdcc95f
RUN git clone https://github.com/owasp-modsecurity/ModSecurity-nginx.git /tmp/ModSecurity-nginx \
    && git -C /tmp/ModSecurity-nginx checkout "${MODSECURITY_NGINX_COMMIT}" \
    && git clone https://github.com/coreruleset/coreruleset.git /tmp/coreruleset \
    && git -C /tmp/coreruleset checkout "${OWASP_CRS_COMMIT}" \
    && curl --fail --location --silent --show-error \
       --retry 5 --retry-all-errors --retry-delay 2 --connect-timeout 20 \
       "https://openresty.org/download/openresty-1.31.9.1.tar.gz" -o /tmp/openresty.tar.gz \
    && echo "${OPENRESTY_SHA256}  /tmp/openresty.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/openresty.tar.gz -C /tmp \
    && cd /tmp/openresty-1.31.9.1/bundle/nginx-1.31.9 \
    && LD_LIBRARY_PATH=/usr/local/modsecurity/lib MODSECURITY_INC=/usr/local/modsecurity/include MODSECURITY_LIB=/usr/local/modsecurity/lib \
       ./configure --with-compat --add-dynamic-module=/tmp/ngx_brotli --add-dynamic-module=/tmp/ModSecurity-nginx \
    && make modules
# The commits the runtime was built from, read from the checkouts themselves, so a cell can report exactly what it runs.
RUN printf '{"crs":"%s","modsecurity":"%s"}\n' "$(git -C /tmp/coreruleset rev-parse HEAD)" "$(git -C /tmp/ModSecurity rev-parse HEAD)" > /tmp/ruleset-versions.json
# The license texts of everything compiled or copied from source above must ship with the binaries.
RUN mkdir /tmp/licenses && cd /tmp \
    && cp ngx_brotli/LICENSE licenses/ngx_brotli.LICENSE \
    && cp ngx_brotli/deps/brotli/LICENSE licenses/brotli.LICENSE \
    && cp ModSecurity/LICENSE licenses/ModSecurity.LICENSE \
    && cp ModSecurity/others/libinjection/COPYING licenses/libinjection.COPYING \
    && cp ModSecurity/others/mbedtls/LICENSE licenses/mbedtls.LICENSE \
    && cp ModSecurity-nginx/LICENSE licenses/ModSecurity-nginx.LICENSE \
    && cp coreruleset/LICENSE licenses/coreruleset.LICENSE

FROM openresty/openresty:1.31.9.1-2-alpine@sha256:604c8c67ac5531f564c4ad282a8c3bb137c5a5ecb6caefb6e4354fae9d96b637
ARG SOURCE_REVISION=development RELEASE_VERSION=development BUILD_DATE=1970-01-01T00:00:00Z
LABEL org.opencontainers.image.source="https://github.com/CDNFoundry/CDNFoundry" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" org.opencontainers.image.description="CDNFoundry OpenResty edge runtime" \
      org.opencontainers.image.licenses="Apache-2.0" org.opencontainers.image.documentation="https://cdnfoundry.github.io/CDNFoundry/"

RUN apk add --no-cache --upgrade 'busybox>=1.37.0-r31' 'libcrypto3>=3.5.8-r0' 'libssl3>=3.5.8-r0' 'musl-utils>=1.2.5-r24' 'libuuid>=2.41.6-r1' 'libcurl>=8.23.0-r0' 'libexpat>=2.10.0-r0' 'brotli-libs>=1.2.1-r0' 'pcre2>=10.49-r0' 'tiff>=4.7.2-r0' 'libxslt>=1.1.43-r4' libgcc libstdc++ lmdb lua5.1-maxminddb libxml2 pcre yajl jemalloc \
    && test -f /usr/lib/libjemalloc.so.2 \
    && addgroup -S -g 10101 cdnf && adduser -S -D -H -u 10101 -G cdnf cdnf \
    && mkdir -p /var/cache/nginx/content/small /var/cache/nginx/content/standard /var/cache/nginx/content/large /var/cache/nginx/content/streaming /var/lib/cdnfoundry/runtime /var/lib/nginx/tmp/client_body /var/lib/nginx/tmp/proxy \
    && chown -R cdnf:cdnf /var/cache/nginx /var/lib/cdnfoundry/runtime /var/lib/nginx/tmp

COPY docker/nginx/openresty.conf /usr/local/openresty/nginx/conf/nginx.conf
COPY --from=module-builder /tmp/openresty-1.31.9.1/bundle/nginx-1.31.9/objs/ngx_http_brotli_filter_module.so /usr/local/openresty/nginx/modules/
COPY --from=module-builder /tmp/openresty-1.31.9.1/bundle/nginx-1.31.9/objs/ngx_http_brotli_static_module.so /usr/local/openresty/nginx/modules/
COPY --from=module-builder /tmp/openresty-1.31.9.1/bundle/nginx-1.31.9/objs/ngx_http_modsecurity_module.so /usr/local/openresty/nginx/modules/
COPY --from=module-builder /usr/local/modsecurity/lib/libmodsecurity.so* /usr/lib/
COPY --from=module-builder /tmp/ModSecurity/modsecurity.conf-recommended /etc/cdnfoundry/modsecurity.conf
COPY --from=module-builder /tmp/ModSecurity/unicode.mapping /etc/cdnfoundry/unicode.mapping
COPY --from=module-builder /tmp/coreruleset/crs-setup.conf.example /etc/cdnfoundry/crs-setup.conf
COPY --from=module-builder /tmp/coreruleset/rules /etc/cdnfoundry/crs/rules
COPY --from=module-builder /tmp/ruleset-versions.json /etc/cdnfoundry/ruleset-versions.json
COPY --from=module-builder /tmp/licenses /usr/share/licenses/cdnfoundry
COPY LICENSE NOTICE /usr/share/licenses/cdnfoundry/
COPY docker/openresty/datasets/common-passwords.txt /tmp/common-passwords.txt
COPY scripts/ci/build_leaked_passwords.py /tmp/build_leaked_passwords.py
RUN apk add --no-cache --virtual .dataset-build python3 && python3 /tmp/build_leaked_passwords.py /tmp/common-passwords.txt /etc/cdnfoundry/leaked-passwords.sha256 \
    && rm -f /tmp/common-passwords.txt /tmp/build_leaked_passwords.py && apk del .dataset-build
COPY docker/openresty/waf.conf /etc/cdnfoundry/waf.conf
COPY docker/openresty/waf-score.conf /etc/cdnfoundry/waf-score.conf
COPY core/resources/contracts/crs-rules.json /tmp/crs-rules.json
RUN set -eu; n=0; \
    for prefix in $(grep -o '"[0-9][0-9][0-9]": {' /tmp/crs-rules.json | grep -o '[0-9][0-9][0-9]'); do \
      n=$((n+1)); echo "SecRule REQUEST_HEADERS:X-CDNF-Internal-WAF-Off \"@contains ,${prefix},\" \"id:$((1100000+n)),phase:1,pass,nolog,ctl:ruleRemoveById=${prefix}000-${prefix}999\""; \
    done > /etc/cdnfoundry/waf-controls.conf; \
    for rule in $(grep -o '"id": [0-9]*' /tmp/crs-rules.json | grep -o '[0-9]*$'); do \
      n=$((n+1)); echo "SecRule REQUEST_HEADERS:X-CDNF-Internal-WAF-Off \"@contains ,${rule},\" \"id:$((1100000+n)),phase:1,pass,nolog,ctl:ruleRemoveById=${rule}\""; \
    done >> /etc/cdnfoundry/waf-controls.conf; \
    rm /tmp/crs-rules.json
RUN sed -i 's/^SecRuleEngine .*/SecRuleEngine On/' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's/^SecAuditEngine .*/SecAuditEngine RelevantOnly/' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's/^SecAuditLogParts .*/SecAuditLogParts AHZ/' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's/^SecAuditLogType .*/SecAuditLogType Serial/' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's#^SecAuditLog .*#SecAuditLog /dev/stderr#' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's/^SecDebugLogLevel .*/SecDebugLogLevel 0/' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's/^SecRequestBodyNoFilesLimit .*/SecRequestBodyNoFilesLimit 1048576/' /etc/cdnfoundry/modsecurity.conf \
    && grep -q '^SecRequestBodyNoFilesLimit 1048576$' /etc/cdnfoundry/modsecurity.conf \
    && sed -i 's#^SecUnicodeMapFile .*#SecUnicodeMapFile /etc/cdnfoundry/unicode.mapping 20127#' /etc/cdnfoundry/modsecurity.conf \
    && find /etc/cdnfoundry/crs/rules -type f -name '*.conf' -exec sed -i -E \
       -e 's/phase:([1-5]),/phase:\1,nolog,/g' \
       -e 's/^([[:space:]]*)log,\\$/\1nolog,\\/' {} + \
    && find /etc/cdnfoundry/crs/rules -type f -name 'REQUEST-9*.conf' -exec sed -i -E \
       -e "s/setvar:'tx\\.inbound_anomaly_score_pl([1-4])=\\+%\\{tx\\.[a-z]+_anomaly_score\\}'/setvar:'tx.cdnf_matched=%{tx.cdnf_matched}|%{rule.id}',&/" {} + \
    && test "$(grep -h -c "tx.cdnf_matched=" /etc/cdnfoundry/crs/rules/REQUEST-941-APPLICATION-ATTACK-XSS.conf)" -gt 20
COPY docker/nginx/edge-runtime.conf /etc/nginx/conf.d/default.conf
COPY docker/nginx/proxy-cache.conf /etc/nginx/proxy-cache.conf
COPY docker/nginx/cache-upstream.conf /etc/nginx/cache-upstream.conf
COPY docker/nginx/origin-proxy.conf docker/nginx/origin-classic.conf docker/nginx/origin-check.conf /etc/nginx/
COPY docker/openresty/runtime.lua /etc/cdnfoundry/runtime.lua
COPY docker/openresty/runtime_store.lua /etc/cdnfoundry/runtime_store.lua
COPY docker/openresty/geoip.lua /etc/cdnfoundry/geoip.lua
COPY docker/openresty/edge_pages.lua /etc/cdnfoundry/edge_pages.lua
COPY docker/openresty/edge_pages_short.lua /etc/cdnfoundry/edge_pages_short.lua
COPY docker/openresty/cache_key.lua /etc/cdnfoundry/cache_key.lua
COPY docker/openresty/waf_body.lua /etc/cdnfoundry/waf_body.lua
COPY docker/openresty/safe_upload.lua /etc/cdnfoundry/safe_upload.lua
COPY docker/openresty/domain_budget.lua /etc/cdnfoundry/domain_budget.lua
COPY docker/openresty/lru.lua /etc/cdnfoundry/lru.lua
COPY docker/openresty/client_key.lua /etc/cdnfoundry/client_key.lua
COPY docker/openresty/ip_list.lua /etc/cdnfoundry/ip_list.lua
COPY docker/openresty/crawler.lua /etc/cdnfoundry/crawler.lua
COPY docker/openresty/listed_networks.lua /etc/cdnfoundry/listed_networks.lua
COPY docker/openresty/virtual_patches.lua /etc/cdnfoundry/virtual_patches.lua
COPY core/resources/contracts/virtual-patches.json /etc/cdnfoundry/virtual-patches.json
COPY docker/openresty/request_counts.lua /etc/cdnfoundry/request_counts.lua
COPY docker/openresty/origin_tls.lua /etc/cdnfoundry/origin_tls.lua
COPY docker/openresty/origin_key_exchange.lua /etc/cdnfoundry/origin_key_exchange.lua
COPY docker/openresty/tls_cache.lua /etc/cdnfoundry/tls_cache.lua
COPY docker/openresty/origin_resolver.lua /etc/cdnfoundry/origin_resolver.lua
COPY docker/openresty/load_balancing.lua /etc/cdnfoundry/load_balancing.lua
COPY docker/openresty/origin_health.lua /etc/cdnfoundry/origin_health.lua
COPY docker/openresty/peer_cache.lua /etc/cdnfoundry/peer_cache.lua
COPY docker/openresty/peer_ring.lua /etc/cdnfoundry/peer_ring.lua
COPY docker/openresty/cache_tier.lua /etc/cdnfoundry/cache_tier.lua
COPY docker/nginx/peer-http.conf /etc/nginx/peer/peer-http.conf
COPY docker/nginx/peer-hop.conf /etc/nginx/peer/peer-hop.conf
COPY docker/nginx/peer-cache.conf /etc/nginx/peer/peer-cache.conf
COPY docker/nginx/peer-server.conf /etc/nginx/peer/peer-server.conf
COPY docker/nginx/peer-headers.conf /etc/nginx/peer/peer-headers.conf
COPY docker/nginx/tier-http.conf /etc/nginx/peer/tier-http.conf
COPY docker/nginx/tier-hop.conf /etc/nginx/peer/tier-hop.conf
COPY docker/openresty/challenge_solver.js /etc/cdnfoundry/challenge_solver.js
COPY --chmod=755 docker/openresty/entrypoint.sh /usr/local/bin/cdnfoundry-edge-entrypoint
COPY --chmod=755 docker/openresty/host-network.sh /usr/local/bin/cdnfoundry-edge-host-network

# A patch set the cell would not use fails the build, so it never replaces the one in the running release.
RUN printf 'events {}\nhttp {\n lua_package_path "/etc/cdnfoundry/?.lua;/usr/local/openresty/lualib/?.lua;;";\n init_by_lua_block { os.exit(require("virtual_patches").load("/etc/cdnfoundry/virtual-patches.json") and 0 or 1) }\n}\n' > /tmp/check.conf \
    && openresty -c /tmp/check.conf && rm /tmp/check.conf

ENTRYPOINT ["/usr/local/bin/cdnfoundry-edge-entrypoint"]
CMD ["/usr/local/openresty/bin/openresty", "-g", "daemon off;"]
