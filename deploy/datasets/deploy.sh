#!/bin/bash
set -euo pipefail

revision="${SSH_ORIGINAL_COMMAND:-}"
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Expected a full lowercase Git commit SHA as the SSH command" >&2
    exit 1
fi

image="datasets-generator:$revision"
docker build --file Dockerfile.datasets --tag "$image" \
    --label "org.opencontainers.image.revision=$revision" -
docker run --rm --network none --entrypoint python "$image" -c 'import run'
docker tag "$image" datasets-generator:latest
echo "Deployed dataset generator revision $revision; the next scheduled run will use it."
