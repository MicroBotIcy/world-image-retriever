#!/bin/sh
# Build the image on the remote host and prepare writable output.
# Usage: deploy/remote.sh [user@host]   (default host alias: homebeast)
set -eu
HOST=${1:-homebeast}
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DEST=/srv/image-mask

ssh "$HOST" "sudo mkdir -p '$DEST' '$DEST/data' '$DEST/output' && sudo chown -R \$(id -u):\$(id -g) '$DEST'"
tar -C "$ROOT" -czf - Dockerfile worker.py server.py README.md | ssh "$HOST" "tar -xzf - -C '$DEST'"
ssh "$HOST" "cd '$DEST' && podman build -t localhost/world-image-retriever . && podman tag localhost/world-image-retriever localhost/image-mask-mcp"

cat <<EOF
Installed $HOST:$DEST. Connect an MCP client over SSH stdio:
  ssh $HOST "podman run --rm -i --userns=keep-id -v $DEST/data:/app/data:ro,Z -v $DEST/output:/app/output:rw,Z localhost/world-image-retriever"
EOF
