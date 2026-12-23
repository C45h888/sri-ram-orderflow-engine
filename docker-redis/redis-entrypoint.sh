#!/bin/sh
# Redis and its two authenticated maintenance workers share /data and a
# private Unix socket. The shell supervises those three children.

set -e

# Build the complete policy BEFORE redis-server can accept connections.
# Never write credentials or ACL rules to the persistence volume.
ACL_DIR=$(mktemp -d /tmp/marketflow-redis-acl.XXXXXX)
ACL_FILE="$ACL_DIR/users.acl"
REDIS_PID=
CLEANER_PID=
PRUNE_PID=

stop_child() {
  if [ -n "$1" ]; then
    kill -TERM "$1" 2>/dev/null || true
  fi
}

shutdown() {
  stop_child "$PRUNE_PID"
  stop_child "$CLEANER_PID"
  stop_child "$REDIS_PID"
  if [ -n "$REDIS_PID" ]; then
    wait "$REDIS_PID" 2>/dev/null || true
  fi
  exit 0
}

trap 'rm -f -- "$ACL_FILE"; rmdir -- "$ACL_DIR"' EXIT
trap shutdown TERM INT
python3 -B /usr/local/bin/redis_access.py generate-acl "$ACL_FILE"

# Phase H1 (docs/HORIZON_RETENTION_SPEC.md §1.3): the widened raw
# retention (12h, time-trimmed) needs the larger cap — 3 GB hard cap with
# allkeys-lru eviction. The poller's boot-time budget guard makes this
# contract observable at every start. 64 MB / 100% rewrite threshold +
# RDB-preamble AOF = small, frequent, crash-safe rewrites instead of one
# giant fragmented rewrite every few hours.

redis-server \
  --aclfile "$ACL_FILE" \
  --appendonly yes \
  --appendfsync everysec \
  --maxmemory "${REDIS_MAXMEMORY:-1400mb}" \
  --maxmemory-policy allkeys-lru \
  --auto-aof-rewrite-min-size 64mb \
  --auto-aof-rewrite-percentage 100 \
  --aof-use-rdb-preamble yes \
  --save 60 1000 \
  --unixsocket /tmp/redis.sock \
  --unixsocketperm 700 \
  --daemonize no &
REDIS_PID=$!

# A live socket is not readiness while Redis loads the dataset. Require the
# same positive/negative auth checks as the container health check before
# starting maintenance. If Redis rejects startup, propagate its exit status.
while ! python3 -B /usr/local/bin/redis_access.py healthcheck; do
  if ! kill -0 "$REDIS_PID" 2>/dev/null; then
    wait "$REDIS_PID"
    exit 1
  fi
  sleep 0.5
done

# Start the cleaner in the background.
python3 -B /usr/local/bin/telemetry_hygiene_local.py >&2 &
CLEANER_PID=$!

# Start the retention worker in the background (time-vector pruning).
python3 -B /usr/local/bin/redis_prune_local.py >&2 &
PRUNE_PID=$!

# Block on redis-server; if it dies, the container exits and
# the orchestrator restart policy kicks in.
RC=0
wait "$REDIS_PID" || RC=$?
stop_child "$PRUNE_PID"
stop_child "$CLEANER_PID"
exit "$RC"
