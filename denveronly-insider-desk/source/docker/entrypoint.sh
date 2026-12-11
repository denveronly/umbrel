#!/bin/sh
# Start as the unprivileged `desk` user (uid 1000).
#
# Umbrel starts the container as 1000:1000 already, so this is a straight exec.
# With plain `docker compose`, Docker creates a missing ./data folder as root;
# in that case fix the ownership once and then drop root for good.
set -eu

DATA_DIR="${DATA_DIR:-/data}"

if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR"
  if [ "$(stat -c %u "$DATA_DIR")" != "1000" ]; then
    chown -R 1000:1000 "$DATA_DIR"
  fi
  exec setpriv --reuid=1000 --regid=1000 --init-groups "$@"
fi

if [ ! -w "$DATA_DIR" ]; then
  echo "insider-desk: $DATA_DIR is not writable by uid $(id -u)." >&2
  echo "insider-desk: on the host run: sudo chown -R $(id -u):$(id -g) <your data folder>" >&2
  exit 1
fi

exec "$@"
