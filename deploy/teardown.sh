#!/usr/bin/env bash
# Back up all app data to a timestamped tarball in $HOME, then stop/remove
# the container. Afterwards delete the VM in the Google Cloud console
# (see GCP-RUNBOOK.md) so nothing keeps running.
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/soundtst}"
CONTAINER="${CONTAINER:-soundtst}"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$HOME/soundtst-data-$STAMP.tar.gz"
BACKED=0

if docker info >/dev/null 2>&1; then DOCKER=docker; else DOCKER="sudo docker"; fi

if [ -d "$APP_DIR/data" ]; then
  echo "==> Backing up $APP_DIR/data -> $OUT"
  tar czf "$OUT" -C "$APP_DIR" data
  BACKED=1
else
  echo "WARNING: no data directory at $APP_DIR/data - nothing to back up."
fi

$DOCKER stop "$CONTAINER" >/dev/null 2>&1 || true
$DOCKER rm "$CONTAINER" >/dev/null 2>&1 || true

ZONE="$(curl -s -m 2 -H 'Metadata-Flavor: Google' 'http://metadata.google.internal/computeMetadata/v1/instance/zone' 2>/dev/null | sed 's|.*/||' || true)"
NAME="$(curl -s -m 2 -H 'Metadata-Flavor: Google' 'http://metadata.google.internal/computeMetadata/v1/instance/name' 2>/dev/null || true)"

echo
echo "Container stopped."
if [ "$BACKED" = "1" ]; then
  echo "Backup saved at: $OUT"
  echo "Download it to your own machine (run this on YOUR computer):"
  echo "  gcloud compute scp ${NAME:-soundtst}:$OUT . --zone=${ZONE:-us-central1-a}"
fi
echo "Finally, delete the VM in the console: Compute Engine > VM instances >"
echo "the row's menu > Delete, and make sure 'Delete boot disk' is on."
echo "That ends all running resources - nothing left to cost credit."
