#!/bin/bash
set -euo pipefail

revision="${SSH_ORIGINAL_COMMAND:-}"
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Expected a full lowercase Git commit SHA as the SSH command" >&2
    exit 1
fi

install -d -m 700 /var/lib/datasets-deployment
stage="$(mktemp -d /var/lib/datasets-deployment/.incoming.XXXXXXXX)"
trap 'rm -rf -- "$stage"' EXIT
tar -xf - -C "$stage"
if [[ ! -f "$stage/deploy/datasets/deploy.sh" ]]; then
    echo "Deployment archive is missing deploy/datasets/deploy.sh" >&2
    exit 1
fi
bash "$stage/deploy/datasets/deploy.sh" "$revision" "$stage"
