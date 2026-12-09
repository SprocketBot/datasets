#!/bin/bash
set -euo pipefail

revision="${SSH_ORIGINAL_COMMAND:-}"
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Expected a full lowercase Git commit SHA as the SSH command" >&2
    exit 1
fi

image="datasets-generator:$revision"
exec 9>/run/lock/datasets-execution.lock
while true; do
    if ! systemctl is-active --quiet datasets.timer; then
        echo "datasets.timer is not active; refusing deployment" >&2
        exit 1
    fi
    next_run="$(systemctl show datasets.timer --property=NextElapseUSecRealtime --value)"
    if ! next_epoch="$(date -d "$next_run" +%s)"; then
        echo "Cannot determine the next datasets.timer run: $next_run" >&2
        exit 1
    fi
    now="$(date +%s)"
    if (( next_epoch - now > 600 )) && flock -n 9; then
        service_state="$(systemctl show datasets.service --property=ActiveState --value)"
        case "$service_state" in
            inactive|failed) break ;;
            active|activating|deactivating|reloading|maintenance)
                flock -u 9
                ;;
            *)
                echo "Cannot determine datasets.service state: $service_state" >&2
                exit 1
                ;;
        esac
    fi
    echo "Waiting for dataset generation to finish and a safe deployment window."
    sleep 30
done

docker build --file Dockerfile.datasets --tag "$image" \
    --label "org.opencontainers.image.revision=$revision" -
docker run --rm --network none --entrypoint python "$image" -c 'import run'
docker tag "$image" datasets-generator:latest
echo "Deployed dataset generator revision $revision; the next scheduled run will use it."
