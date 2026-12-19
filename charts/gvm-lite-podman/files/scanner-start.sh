#!/bin/bash
# SPDX-FileCopyrightText: 2026 Greenbone AG
# SPDX-License-Identifier: AGPL-3.0-only
# Compatibility entrypoint for the pinned scanner only. Do not modify the image
# or host; a restarted container may already have cleared these file capabilities.
set -euo pipefail
scanner=/usr/local/sbin/openvas
caps=$(getcap "$scanner")
case "$caps" in
  "$scanner cap_net_admin,cap_net_raw=eip") setcap -r "$scanner" ;;
  '') ;;
  *) echo 'Unexpected scanner file capabilities' >&2; exit 1 ;;
esac

# kube play may retain a stale socket after a stop. Refuse a responding server.
mkdir -p /var/log/notus-scanner /var/lib/openvas
install -d -m 0750 -o gvm -g gvm /run/redis /run/ospd
socket=/run/redis/redis.sock
ping_redis() {
  local reply
  reply=$(timeout 2 sudo -u gvm redis-cli -s "$socket" PING) && [[ $reply == PONG ]]
}
if [[ -S $socket ]] && ping_redis; then
  echo 'Redis socket already in use' >&2
  exit 1
fi
sudo -u gvm redis-server /etc/redis/redis.conf --daemonize yes \
  --dir /run/redis --pidfile /run/redis/redis.pid
for _ in {1..30}; do
  if [[ -S $socket ]] && ping_redis; then
    export GNUPGHOME=/var/lib/greenbone/gpg
    exec sudo -u gvm "$@"
  fi
  sleep 1
done
echo 'Private Redis did not respond as gvm' >&2
exit 1
