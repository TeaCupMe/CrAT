#!/bin/sh
# Sourced by the official PostgreSQL entrypoint on a fresh volume only.
psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres <<'SQL'
\getenv name APP_USER
\getenv password APP_PASSWORD
CREATE ROLE :"name" LOGIN PASSWORD :'password';
CREATE DATABASE :"name" OWNER :"name" ENCODING 'UTF8';
SQL
