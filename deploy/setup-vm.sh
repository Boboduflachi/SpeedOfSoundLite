#!/usr/bin/env bash
# One-shot deploy of Soundtst on a fresh Debian/Ubuntu VM (Google Cloud trial).
# Safe to re-run: it pulls the latest branch, rebuilds, and restarts the
# container while keeping all data in ./data.
#
# Usage:  ./deploy/setup-vm.sh
# Env overrides: REPO_URL, BRANCH, APP_DIR, PORT, SOUNDTST_ADMIN_PASSWORD, GIT_TOKEN
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Boboduflachi/soundtst.git}"
BRANCH="${BRANCH:-arena/faafc672-soundtst}"
APP_DIR="${APP_DIR:-$HOME/soundtst}"
CONTAINER="${CONTAINER:-soundtst}"
IMAGE="${IMAGE:-soundtst:latest}"
PORT="${PORT:-8000}"

echo "==> Soundtst VM setup (branch: $BRANCH)"

# --- admin password (seeds the 'admin' account on first boot only) ---
if [ -z "${SOUNDTST_ADMIN_PASSWORD:-}" ]; then
  read -rsp "Admin password for first boot (login user will be 'admin'): " SOUNDTST_ADMIN_PASSWORD
  echo
  [ -n "$SOUNDTST_ADMIN_PASSWORD" ] || { echo "Password cannot be empty."; exit 1; }
fi

# --- base tools ---
if ! command -v git >/dev/null 2>&1 || ! command -v docker >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
  echo "==> Installing git + docker + curl (one-time)..."
  sudo apt-get update
  sudo apt-get install -y git docker.io curl
  sudo systemctl enable --now docker || true
fi

# Use docker without sudo when possible.
if docker info >/dev/null 2>&1; then DOCKER=docker; else DOCKER="sudo docker"; fi

# --- code ---
if [ -d "$APP_DIR/.git" ]; then
  echo "==> Updating existing checkout in $APP_DIR"
  git -C "$APP_DIR" fetch origin "$BRANCH"
  git -C "$APP_DIR" reset --hard "origin/$BRANCH"
else
  echo "==> Cloning $REPO_URL (branch $BRANCH) into $APP_DIR"
  CLONE_URL="$REPO_URL"
  if [ -n "${GIT_TOKEN:-}" ]; then
    CLONE_URL="https://oauth2:${GIT_TOKEN}@github.com/Boboduflachi/soundtst.git"
  fi
  git clone -b "$BRANCH" --single-branch "$CLONE_URL" "$APP_DIR"
  if [ -n "${GIT_TOKEN:-}" ]; then
    git -C "$APP_DIR" remote set-url origin "$REPO_URL"
  fi
fi

mkdir -p "$APP_DIR/data"

# --- build + (re)start ---
echo "==> Building image (first build downloads Python + ffmpeg, takes a few minutes)..."
$DOCKER build -t "$IMAGE" "$APP_DIR"
$DOCKER rm -f "$CONTAINER" >/dev/null 2>&1 || true
echo "==> Starting container..."
$DOCKER run -d --restart unless-stopped --name "$CONTAINER" \
  -v "$APP_DIR/data:/app/data" \
  -e SOUNDTST_ADMIN_PASSWORD="$SOUNDTST_ADMIN_PASSWORD" \
  -e SOUNDTST_DATA_DIR=/app/data \
  -p "$PORT:8000" "$IMAGE"

# --- verify ---
echo "==> Waiting for the app to answer..."
ok=""
for _ in $(seq 1 30); do
  if curl -sf "http://127.0.0.1:$PORT/" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
EXT_IP="$(curl -s -m 2 -H 'Metadata-Flavor: Google' 'http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip' 2>/dev/null || true)"
EXT_IP="${EXT_IP:-<your-VM-external-IP>}"
echo
if [ -n "$ok" ]; then
  echo "Soundtst is up:  http://$EXT_IP:$PORT"
else
  echo "WARNING: app did not answer yet. Check: $DOCKER logs -f $CONTAINER"
fi
echo "Login: user 'admin' with the password you set (change it later in Settings > Security)."
echo "Logs:  $DOCKER logs -f $CONTAINER"
echo "When done:  $APP_DIR/deploy/teardown.sh   (backs up data, then stop the app)"
