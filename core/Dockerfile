# Swoole (Apache-2.0) for the optional Octane mode, built from a pinned source archive in its own stage. The extension is
# copied into the runtime without being enabled: PHP-FPM and every other process of the image never load it.
FROM php:8.5-fpm-alpine@sha256:98137cc24e27c590d48e555151b15083d0c98a1b162acce91f02cec6c2011d8b AS swoole

RUN apk add --no-cache $PHPIZE_DEPS linux-headers openssl-dev \
    && curl -fsSL -o /tmp/swoole.tgz https://pecl.php.net/get/swoole-6.3.2.tgz \
    && echo 'c30c02e4b80047fe7b9f034672499e76239936b6ae068e648e2e90ba97ddda50  /tmp/swoole.tgz' | sha256sum -c - \
    && mkdir /tmp/swoole && tar -xzf /tmp/swoole.tgz -C /tmp/swoole --strip-components=1 \
    && cd /tmp/swoole && phpize && ./configure --enable-swoole && make -j"$(nproc)" \
    && strip --strip-unneeded modules/swoole.so && cp modules/swoole.so /tmp/swoole.so

FROM php:8.5-fpm-alpine@sha256:98137cc24e27c590d48e555151b15083d0c98a1b162acce91f02cec6c2011d8b AS php-dependencies

RUN apk add --no-cache --upgrade 'curl>=8.22.0-r0' 'libcurl>=8.22.0-r0' 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' 'musl-utils>=1.2.6-r3' 'openssl>=3.5.10-r0' 'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32' 'libexpat>=2.10.0-r0' 'libxml2>=2.13.9-r5' 'bind-tools>=9.20.29-r0' icu-libs 'libpq>=18.7-r0' 'sqlite-libs>=3.54.1-r1' libzip libmaxminddb nginx supervisor su-exec postgresql-client restic \
    && apk add --no-cache --virtual .build-deps $PHPIZE_DEPS icu-dev postgresql-dev libzip-dev \
    && docker-php-ext-install intl pcntl pdo_pgsql zip \
    && apk del .build-deps

# The extension links against libstdc++, which icu-libs already brings.
RUN --mount=type=bind,from=swoole,source=/tmp/swoole.so,target=/tmp/swoole.so \
    cp /tmp/swoole.so "$(php-config --extension-dir)/swoole.so" && mkdir -p /usr/local/etc/php/octane.d

WORKDIR /app

COPY --from=composer:2@sha256:629d4ef35e75349d452851637d37a40ac33a09d6ac010139020603d79713d9bf /usr/bin/composer /usr/bin/composer
COPY composer.json composer.lock ./
RUN --mount=type=cache,target=/tmp/composer-cache \
    set -eu; \
    for attempt in 1 2 3 4 5; do \
        if COMPOSER_CACHE_DIR=/tmp/composer-cache COMPOSER_MAX_PARALLEL_HTTP=4 COMPOSER_IPRESOLVE=4 \
            composer install --no-dev --no-interaction --no-progress --prefer-install=auto --no-scripts --classmap-authoritative; then \
            exit 0; \
        fi; \
        if [ "${attempt}" -eq 5 ]; then exit 1; fi; \
        sleep $((attempt * 5)); \
    done

FROM node:26-alpine@sha256:86e5f875d14818ce8131f24a3e8936c20694140045b8f03b645e60534852424e AS frontend-assets

WORKDIR /app

COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund

COPY resources ./resources
COPY app/Filament ./app/Filament
COPY vite.config.js ./
COPY --from=php-dependencies /app/vendor/laravel/framework/src/Illuminate/Pagination/resources/views ./vendor/laravel/framework/src/Illuminate/Pagination/resources/views
COPY --from=php-dependencies /app/vendor/filament ./vendor/filament
RUN mkdir -p storage/framework/views \
    && npm run build

FROM scratch AS frontend-assets-export

COPY --from=frontend-assets /app/public/build /

FROM php-dependencies AS php-base

COPY . .
COPY --from=frontend-assets /app/public/build ./public/build
RUN composer dump-autoload --no-dev --classmap-authoritative \
    && php artisan filament:assets \
    && mkdir -p storage/framework/cache storage/framework/sessions storage/framework/views storage/logs bootstrap/cache \
    && chown -R www-data:www-data storage bootstrap/cache

COPY docker/php/cdnfoundry.ini /usr/local/etc/php/conf.d/zz-cdnfoundry.ini
COPY docker/php/entrypoint.sh /usr/local/bin/cdnf-entrypoint
COPY docker/octane/swoole.ini /usr/local/etc/php/octane.d/swoole.ini
COPY docker/octane/serve.sh /usr/local/bin/cdnf-octane
COPY docker/backup/create.sh /usr/local/bin/cdnf-backup-create
COPY docker/backup/restore.sh /usr/local/bin/cdnf-backup-restore
COPY docker/backup/restore-rollups.sh /usr/local/bin/cdnf-backup-restore-rollups
COPY docker/backup/restore-usage.sh /usr/local/bin/cdnf-backup-restore-usage
RUN chmod +x /usr/local/bin/cdnf-entrypoint /usr/local/bin/cdnf-backup-create /usr/local/bin/cdnf-backup-restore /usr/local/bin/cdnf-backup-restore-rollups /usr/local/bin/cdnf-backup-restore-usage /usr/local/bin/cdnf-octane

ENTRYPOINT ["cdnf-entrypoint"]
CMD ["php-fpm", "-F"]

FROM php-base AS development
# The browser suite runs on a file-backed SQLite database, whose schema Laravel loads with the sqlite3 tool.
RUN apk add --no-cache sqlite
RUN --mount=type=cache,target=/tmp/composer-cache \
    set -eu; \
    for attempt in 1 2 3 4 5; do \
        if COMPOSER_CACHE_DIR=/tmp/composer-cache COMPOSER_MAX_PARALLEL_HTTP=4 COMPOSER_IPRESOLVE=4 \
            composer install --no-interaction --no-progress --prefer-install=auto; then \
            exit 0; \
        fi; \
        if [ "${attempt}" -eq 5 ]; then exit 1; fi; \
        sleep $((attempt * 5)); \
    done
RUN mv /app/vendor /opt/cdnf-vendor

FROM php-base AS production
ARG SOURCE_REVISION=development RELEASE_VERSION=development BUILD_DATE=1970-01-01T00:00:00Z
COPY --from=assistant-docs /guides /opt/cdnfoundry/docs/guides
COPY --from=assistant-docs /reference /opt/cdnfoundry/docs/reference
COPY --from=assistant-docs /handbook /opt/cdnfoundry/docs/handbook
COPY --from=assistant-docs /troubleshooting /opt/cdnfoundry/docs/troubleshooting
COPY --from=assistant-docs /operations/backup-and-recovery.md /operations/runbooks.md /operations/scaling.md /operations/monitoring.md /operations/fleet-rollouts.md /operations/dns-nodes.md /operations/security-updates.md /operations/signing-key-rotation.md /opt/cdnfoundry/docs/operations/
COPY --from=assistant-docs /deployment/upgrade.md /deployment/production-fleet-operator-guide.md /opt/cdnfoundry/docs/deployment/
ENV ASSISTANT_DOCUMENTATION_PATH=/opt/cdnfoundry/docs ASSISTANT_DOCUMENTATION_VERSION=${RELEASE_VERSION} CDNF_RELEASE_VERSION=${RELEASE_VERSION}
LABEL org.opencontainers.image.source="https://github.com/CDNFoundry/CDNFoundry" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" org.opencontainers.image.description="CDNFoundry Laravel control plane" \
      org.opencontainers.image.licenses="Apache-2.0" org.opencontainers.image.documentation="https://cdnfoundry.github.io/CDNFoundry/"
