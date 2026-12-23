#!/bin/bash
set -euo pipefail

revision="${1:-}"
stage="${2:-}"
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ || ! -d "$stage" ]]; then
    echo "Expected a full Git commit SHA and staged repository" >&2
    exit 1
fi

uid="$(id -u)"
if [[ "$uid" == 0 ]]; then
    echo "Rootless deployment must not run as root" >&2
    exit 1
fi
export XDG_RUNTIME_DIR="/run/user/$uid"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/docker.sock"
unset DOCKER_CONTEXT

state="$HOME/.local/state/datasets"
deployment="$HOME/.local/state/datasets-deployment"
unit_dir="$HOME/.config/systemd/user"
bootstrap="$HOME/.local/bin/deploy-datasets"
image="datasets-generator:$revision"
install -d -m 700 "$state"
exec 9>"$state/execution.lock"
while true; do
    if ! systemctl --user is-active --quiet datasets.timer; then
        echo "datasets.timer is not active; refusing deployment" >&2
        exit 1
    fi
    next_run="$(systemctl --user show datasets.timer --property=NextElapseUSecRealtime --value)"
    if ! next_epoch="$(date -d "$next_run" +%s)"; then
        echo "Cannot determine the next datasets.timer run: $next_run" >&2
        exit 1
    fi
    now="$(date +%s)"
    if (( next_epoch - now > 600 )) && flock -n 9; then
        service_state="$(systemctl --user show datasets.service --property=ActiveState --value)"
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

bash -n "$stage/deploy/datasets/rootless/deploy-bootstrap.sh"
bash -n "$stage/deploy/datasets/rootless/deploy.sh"
systemd-analyze --user verify "$stage/deploy/datasets/rootless/datasets.service" "$stage/deploy/datasets/rootless/datasets.timer"
docker build --pull --file "$stage/Dockerfile.datasets" --tag "$image" \
    --label "org.opencontainers.image.revision=$revision" "$stage"
docker run --rm --network none --entrypoint python "$image" -c 'import run'

install -d -m 700 "$deployment/releases"
release="$(mktemp -d "$deployment/releases/$revision.XXXXXXXX")"
rmdir "$release"
mv "$stage" "$release"

backup="$(mktemp -d "$deployment/.rollback.XXXXXXXX")"
cp -p "$unit_dir/datasets.service" "$backup/datasets.service"
cp -p "$unit_dir/datasets.timer" "$backup/datasets.timer"
cp -p "$bootstrap" "$backup/deploy-datasets"
previous_image="$(docker image inspect datasets-generator:latest --format '{{.Id}}')"
timer_changed=0
if ! cmp -s "$release/deploy/datasets/rootless/datasets.timer" "$unit_dir/datasets.timer"; then
    timer_changed=1
fi

rollback() {
    echo "Deployment failed; restoring previous image, units, and bootstrap." >&2
    local failed=0
    install -m 644 "$backup/datasets.service" "$unit_dir/datasets.service" || failed=1
    install -m 644 "$backup/datasets.timer" "$unit_dir/datasets.timer" || failed=1
    install -m 755 "$backup/deploy-datasets" "$bootstrap" || failed=1
    if [[ -n "${new_bootstrap:-}" ]]; then rm -f -- "$new_bootstrap" || failed=1; fi
    systemctl --user daemon-reload || failed=1
    if (( timer_changed )); then systemctl --user restart datasets.timer || failed=1; fi
    docker tag "$previous_image" datasets-generator:latest || failed=1
    if (( failed )); then
        echo "Rollback incomplete; manual inspection is required." >&2
    fi
}
trap 'exit 1' HUP INT TERM
trap 'rollback' EXIT
install -m 644 "$release/deploy/datasets/rootless/datasets.service" "$unit_dir/datasets.service"
install -m 644 "$release/deploy/datasets/rootless/datasets.timer" "$unit_dir/datasets.timer"
systemctl --user daemon-reload
if (( timer_changed )); then systemctl --user restart datasets.timer; fi
docker tag "$image" datasets-generator:latest
new_bootstrap="$(mktemp "$(dirname "$bootstrap")/.datasets-deploy.XXXXXXXX")"
install -m 755 "$release/deploy/datasets/rootless/deploy-bootstrap.sh" "$new_bootstrap"
mv -f "$new_bootstrap" "$bootstrap"
new_bootstrap=""
ln -s "releases/${release##*/}" "$backup/current"
mv -Tf "$backup/current" "$deployment/current"
trap - EXIT HUP INT TERM
rm -rf -- "$backup"
echo "Deployed dataset generator revision $revision; the next scheduled run will use it."
