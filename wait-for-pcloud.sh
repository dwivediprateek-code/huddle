#!/usr/bin/env bash
# Wait for the pCloud FUSE drive before Huddle writes into ~/pCloudDrive.
# If the drive is not mounted, Huddle's startup would create real local
# directories in the mountpoint, and pCloud then refuses to mount over a
# non-empty directory (see ~/.config/pcloud/logs/main.log).
set -u

MOUNT="${PCLOUD_MOUNT:-$HOME/pCloudDrive}"
TIMEOUT="${PCLOUD_WAIT_TIMEOUT:-60}"

for _ in $(seq 1 "$TIMEOUT"); do
  if mountpoint -q "$MOUNT"; then
    exit 0
  fi
  sleep 1
done

echo "wait-for-pcloud: $MOUNT is not mounted after ${TIMEOUT}s; refusing to start." >&2
echo "wait-for-pcloud: this prevents creating local dirs that block pCloud from mounting." >&2
exit 1
