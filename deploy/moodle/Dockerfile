FROM composer:2@sha256:d301f89c4b4af25be5c735b80cac42e3caaa06c638006b10fa81ab39c4d92646 AS source
WORKDIR /app
ARG MOODLE_COMMIT=07e0b772dd712500fb508b6c0515da33f323b1f6
RUN curl -fsSL --retry 3 "https://codeload.github.com/moodle/moodle/tar.gz/${MOODLE_COMMIT}" -o /tmp/moodle.tar.gz \
    && test "$(gzip -dc /tmp/moodle.tar.gz | git get-tar-commit-id)" = "$MOODLE_COMMIT" \
    && tar -xzf /tmp/moodle.tar.gz --strip-components=1 \
    && rm /tmp/moodle.tar.gz
RUN composer install --no-dev --no-scripts --no-plugins --no-interaction --prefer-dist --ignore-platform-req='ext-*'

FROM php:8.4-apache-bookworm@sha256:72f974692444088364ed5a3e0ee089cfffa2fa710874ced3188a7719ca40c6bd
WORKDIR /var/www/html
RUN apt-get update && apt-get install -y --no-install-recommends \
        libfreetype6-dev libicu-dev libjpeg62-turbo-dev libpng-dev libpq-dev libxml2-dev libzip-dev \
    && docker-php-ext-configure gd --with-freetype --with-jpeg \
    && docker-php-ext-install -j4 gd intl pgsql zip exif soap opcache \
    && rm -rf /var/lib/apt/lists/* \
    && cp "$PHP_INI_DIR/php.ini-production" "$PHP_INI_DIR/php.ini" \
    && install -d -o www-data -g www-data -m 0770 /var/moodledata
COPY --from=source /app/ ./
RUN --mount=type=bind,from=source,source=/usr/bin/composer,target=/tmp/composer \
    php /tmp/composer check-platform-reqs --no-dev --no-plugins --no-scripts
COPY deploy/moodle/moodle.ini /usr/local/etc/php/conf.d/moodle.ini
COPY deploy/moodle/apache.conf /etc/apache2/sites-available/000-default.conf
COPY deploy/moodle/config.php ./config.php
COPY integrations/moodle/probe/local_cratprobe/ ./public/local/cratprobe/
# A checkout under umask 077 must still be readable by Apache, cron and the upgrader.
RUN chmod -R u=rwX,go=rX public/local/cratprobe \
    && php -l config.php && php --ri curl >/dev/null && apache2ctl -t
VOLUME ["/var/moodledata"]
CMD ["apache2-foreground"]
