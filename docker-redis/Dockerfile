FROM redis:7.4-alpine

# Telemetry hygiene spec: a tiny Python cleaner runs alongside
# redis-server inside this container. Both share /data (the
# volume) and the local unix socket on /tmp/redis.sock. No
# docker socket is mounted anywhere.

# python3 + pip (the alpine-3.x package name is py3-pip; newer
# alpine has py-pip; try both). The redis PyPI package is
# required by the cleaner script.
RUN apk add --no-cache python3 py3-pip py3-redis 2>/dev/null \
 || apk add --no-cache python3 py-pip 2>/dev/null \
 && pip3 install --no-cache-dir --break-system-packages redis==5.0.4 \
 || pip install --no-cache-dir --break-system-packages redis==5.0.4

COPY telemetry_hygiene_local.py /usr/local/bin/telemetry_hygiene_local.py
COPY redis_prune_local.py      /usr/local/bin/redis_prune_local.py
COPY redis_access.py           /usr/local/bin/redis_access.py
COPY interpret_namespaces.json /usr/local/bin/interpret_namespaces.json
COPY redis-entrypoint.sh      /usr/local/bin/redis-entrypoint.sh
RUN chmod 0755 /usr/local/bin/redis-entrypoint.sh \
    && chmod 0644 /usr/local/bin/telemetry_hygiene_local.py \
       /usr/local/bin/redis_prune_local.py \
       /usr/local/bin/redis_access.py \
       /usr/local/bin/interpret_namespaces.json

# Sane defaults; compose env_file can override.
ENV TELEMETRY_HYGIENE_INTERVAL_S=86400 \
    TELEMETRY_HYGIENE_MIN_AGE_S=3600 \
    TELEMETRY_HYGIENE_DRY_RUN=false \
    REDIS_PRUNE_INTERVAL_S=300 \
    REDIS_PRUNE_DRY_RUN=true \
    REDIS_PRUNE_RAW_RETENTION_S=14400 \
    REDIS_PRUNE_CALC_RETENTION_S=86400 \
    REDIS_PRUNE_RAW_ENTRIES=90 \
    REDIS_PRUNE_RAW_MAX=4096 \
    REDIS_PRUNE_POLL_CADENCE_S=5

EXPOSE 6379
CMD ["/usr/local/bin/redis-entrypoint.sh"]
