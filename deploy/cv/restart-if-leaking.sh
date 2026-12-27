#!/bin/bash
# The cv image leaves connections open (about 180 a day, 96 KB of kernel memory each). Near 1,800 the
# kernel ran out of TCP memory and every app on the VM slowed to about 95 KB/s. A healthy cv has about 20.
set -euo pipefail
CONTAINER=${CONTAINER:-cv-cv-1}
MAX_SOCKETS=${MAX_SOCKETS:-600}
PROC=${PROC:-/proc}

pid=$(docker inspect -f '{{.State.Pid}}' "$CONTAINER")
if [ "$pid" = 0 ]; then echo "$CONTAINER is not running"; exit 1; fi
sockets=$(find "$PROC/$pid/fd" -type l -lname 'socket:*' | wc -l | tr -d ' ')
if [ "$sockets" -le "$MAX_SOCKETS" ]; then echo "$CONTAINER has $sockets open sockets, fine"; exit 0; fi
echo "$CONTAINER has $sockets open sockets, over $MAX_SOCKETS: restarting"
docker restart "$CONTAINER"
