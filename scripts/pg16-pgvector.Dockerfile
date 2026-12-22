# pgvector is not bundled with the upstream postgres image. Keep one derived
# image so runtime recreation does not lose CREATE EXTENSION vector support.
FROM postgres:16-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-16-pgvector \
 && rm -rf /var/lib/apt/lists/*
