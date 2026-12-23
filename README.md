# data

## Dataset deployment

The GitHub dataset workflow runs manually only, as a backup. It uploads
the generated site to GitHub Pages and triggers the Evidence deployment after a
10-minute CDN wait. If the Pages deployment fails, it retries after 10 seconds
and then after another 30 seconds; a third failure stops the workflow before
the Evidence trigger. It has no scheduled or push trigger and does not require
the `DATASETS_DROPLET_ACTIVE` repository variable.

### Droplet deployment

For a security-focused new Droplet using a dedicated account and rootless
Docker, see the [step-by-step setup guide](DROPLET-SETUP.md). The instructions
below describe the existing **rootful** deployment and remain an alternative;
do not install both generators on the same schedule.

The container and systemd timer below are an alternative to the existing
`Generate and Upload Datasets` workflow. They do not activate themselves.
The container runs the queries and uploads datasets to Spaces; it stages the
generated site in the same bucket and dispatches `Publish datasets from Droplet`
to deploy GitHub Pages and trigger Evidence. It waits for that workflow to
finish before the next run. GitHub is still required for publishing.

For staged Evidence freshness verification, the Droplet includes SHA-256 hashes
of each generated Parquet file in the publication dispatch. The existing
10-minute CDN wait remains in place. Evidence can opt in to verifying and
reading the exact matching files; its verification failures are reported by
the separate Evidence workflow, which this service does not wait for.
Legacy staged sites without a manifest still dispatch without hashes.

**Prerequisites:** a Linux machine with Docker and systemd, access to the
PostgreSQL database and Spaces, and a checkout of this repository. Merge the
new publishing workflow into `main` before testing publication. The machine
must have enough disk and memory for the generated datasets. Access to Docker
and to the credentials below should be limited to trusted administrators.

1. Create `/etc/datasets` and `/var/lib/datasets`, owned by root and accessible
   only to root:
   ```sh
   sudo -A install -d -m 700 /etc/datasets /var/lib/datasets
   ```
   Put these root-readable files in `/etc/datasets` (mode `600`):
   - `pgpass`: the same PostgreSQL credentials as `PGPASS_CONTENT`.
   - `aws-creds`: the same dotenv-formatted Spaces settings as
     `AWS_CREDS_CONTENT`, including `DO_REGION_NAME`, `DO_ACCESS_KEY_ID`,
     `DO_SECRET_ACCESS_KEY`, `DO_ENDPOINT_URL`, and `S3_BUCKET_NAME`.
   - `github-token`: a fine-grained GitHub token with **Actions: read and
     write** access to this repository. The publishing workflow uses the
     existing `AWS_CREDS_CONTENT` and `EVIDENCE_REPO_TOKEN` GitHub secrets;
     its Spaces settings must point to the same bucket as the container.
   The Droplet's Spaces key needs access to upload and delete staging objects;
   the GitHub secret's key needs access to download them.

   To transfer the existing GitHub secrets once, merge the
   `Bootstrap dataset credentials` workflow into `main`. Configure repository
   secrets `BOOTSTRAP_SSH_HOST`, `BOOTSTRAP_SSH_USER`,
   `BOOTSTRAP_KNOWN_HOSTS` (a host-key entry verified independently),
   `DO_SSH_KEY`, and `DATASETS_GITHUB_TOKEN`. The SSH key must be authorized
   for that user and usable noninteractively, and the Droplet must accept SSH
   connections from GitHub-hosted runners on port 22. Manually run the
   workflow on `main`; it transfers the two existing credential secrets and
   `DATASETS_GITHUB_TOKEN` into the SSH user's `~/.datasets-bootstrap`
   directory, without modifying `/etc/datasets`.

   Log in as that user and install the staged files, after checking that you
   intend to replace any existing files in `/etc/datasets`:
   ```sh
   sudo -A install -o root -g root -m 600 "$HOME/.datasets-bootstrap/pgpass" /etc/datasets/pgpass
   sudo -A install -o root -g root -m 600 "$HOME/.datasets-bootstrap/aws-creds" /etc/datasets/aws-creds
   sudo -A install -o root -g root -m 600 "$HOME/.datasets-bootstrap/github-token" /etc/datasets/github-token
   ```
   After confirming all three installations succeeded, remove the staging
   copies and directory:
   ```sh
   rm -f -- "$HOME/.datasets-bootstrap/pgpass" "$HOME/.datasets-bootstrap/aws-creds" "$HOME/.datasets-bootstrap/github-token"
   rmdir -- "$HOME/.datasets-bootstrap"
   ```
   Remove the bootstrap secrets from GitHub. Remove the SSH authorization only
   if the key was dedicated to this transfer and is no longer needed. Keep
   `AWS_CREDS_CONTENT`, `PGPASS_CONTENT`, and `EVIDENCE_REPO_TOKEN`: the
   existing workflows still use them.
   The workflow refuses to overwrite an existing staging directory; inspect
   and remove partial staging files before retrying a failed transfer.
2. From the repository root, build the image:
   ```sh
   docker build -f Dockerfile.datasets -t datasets-generator:latest .
   ```
3. Before cutover, test generation with a **separate test bucket** and test
   credentials in a separate directory. This writes datasets to that bucket
   but does not deploy Pages or trigger Evidence:
   ```sh
   docker run --rm --name datasets-generator-test \
     --mount type=bind,src=/path/to/test-credentials,dst=/run/secrets,readonly \
     --mount type=bind,src=/var/lib/datasets,dst=/state \
     -e DATASETS_PUBLISH=0 -e DATASETS_HTML_LOC=your-test-dataset-url \
     datasets-generator:latest
   ```
   The test directory needs `pgpass` and `aws-creds`; use an appropriate
   read-only test database account. Verify the generated datasets in the test
   bucket. The uploader changes bucket access settings, so do not use the
   production bucket for this test.
4. At cutover, ensure the manual-only GitHub workflow has been merged and wait
   for any active `Generate and Upload Datasets` run to finish before starting
   the Droplet. The manual backup remains available. The
   `DATASETS_DROPLET_ACTIVE` repository variable can be removed after merging.
   Install and start the timer:
   ```sh
   sudo -A install -m 644 deploy/datasets/datasets.service deploy/datasets/datasets.timer /etc/systemd/system/
   sudo -A systemctl daemon-reload
   sudo -A systemctl enable --now datasets.timer
   sudo -A systemctl start datasets.service
   ```
   The timer runs at 22 minutes past each hour UTC. The service and container
   name prevent overlapping runs on the machine. Pushes do not start dataset
   generation; automatic image deployment is configured separately below.
   The manual start waits for publication, including the 10-minute CDN delay.
5. Check `sudo -A systemctl status datasets.service datasets.timer` and
   `sudo -A journalctl -u datasets.service -n 100`. Confirm the Pages workflow,
   Evidence dispatch, and public outputs after the first production run.
   Configure external monitoring for service failures and missed runs.

### Automatic image deployment

`Deploy dataset generator to Droplet` deploys each pushed `main` revision, or
can be manually dispatched on `main`. It sends the complete tracked repository,
builds the image, and installs the revision's systemd units and deployment
bootstrap. The snapshot is available at `/var/lib/datasets-deployment/current`;
an existing Git checkout is not modified. It does not start dataset generation,
restart the service, or clear pending publication state. If the timer unit
changes, it reloads and restarts the timer to apply the new schedule.

Deployment waits while `datasets.service` is active or within 10 minutes of
the next timer run. A shared lock prevents builds and service runs from
overlapping; if a build runs past the timer, the service waits for the build
to finish.

When migrating from an older deployment setup, temporarily disable the GitHub
deployment workflow and wait for any active deployment to finish.

One-time setup on the Droplet, from an updated checkout. Stop the timer and
wait for any active `datasets.service` to finish before installing the updated
unit and deployment bootstrap. Do not start a manual run during setup:

```sh
sudo -A systemctl stop datasets.timer
sudo -A systemctl status datasets.service --no-pager
# Wait until the service is no longer active before continuing.
sudo -A install -o root -g root -m 644 deploy/datasets/datasets.service /etc/systemd/system/datasets.service
sudo -A systemctl daemon-reload
sudo -A install -o root -g root -m 755 deploy/datasets/deploy-bootstrap.sh /usr/local/sbin/deploy-datasets
sudo -A systemctl start datasets.timer
```

Optionally save the current image for rollback with
`sudo -A docker tag datasets-generator:latest datasets-generator:pre-autodeploy`.
Do not overwrite that tag if it already identifies a rollback image you need.

Check `sudo -A systemctl status datasets.timer --no-pager`; the timer must be
active to deploy. Deployment fails if the timer is inactive or its next run
cannot be determined. The GitHub job allows up to three hours for waiting and
building; if it times out, inspect the service and manually dispatch again.
With `Persistent=true`, restarting the timer can start a missed run immediately.
Re-enable the deployment workflow if it was disabled for migration.

Create a dedicated, noninteractive deployment SSH key. Authorize its public
key for `root` with this prefix on the same line in `/root/.ssh/authorized_keys`:

```text
restrict,command="flock -x /run/lock/datasets-deploy.lock /usr/local/sbin/deploy-datasets" ssh-ed25519 YOUR_DEPLOYMENT_PUBLIC_KEY
```

If this key and the four secrets below are already configured, keep them; the
forced command path is unchanged.

The forced command accepts only a full commit SHA and serializes deployments.
The host needs Bash, Docker, and `flock` (usually provided by `util-linux`),
and must accept SSH from GitHub-hosted runners on port 22. This key is
privileged: deploying Docker build instructions is effectively root access.
Limit repository write access and protect `main`; never reuse the key for
interactive administration or the disabled credential bootstrap.

Set these GitHub repository **secrets**:

- `DATASETS_DEPLOY_HOST`: the Droplet's SSH hostname or address.
- `DATASETS_DEPLOY_USER`: `root` for the setup above.
- `DATASETS_DEPLOY_KNOWN_HOSTS`: the complete matching host-key entry, verified
  independently through the DigitalOcean console.
- `DATASETS_DEPLOY_SSH_KEY`: the dedicated deployment private key.

The workflow streams committed files over SSH; no GitHub checkout credential
or dataset credentials are transferred to the Droplet. It validates the
systemd units and shell scripts, builds `datasets-generator:<commit SHA>`, and
checks that the runner imports successfully without network access or production
secrets. This is a startup check, not a production generation test. Only after
these checks does it install the units and bootstrap, activate the image, and
switch the `current` snapshot. If activation fails, it attempts to restore the
previous image, units, and bootstrap; check the workflow log for rollback errors.

After setup, manually dispatch the deployment workflow on `main` and verify its
success, then check the next scheduled cycle. Later pushes deploy automatically,
including changes to the deployment scripts and systemd units. Monitor the
workflow separately from dataset publication.

To roll back the image, pause automatic deployments (disable the deployment
workflow) and retag a known-good commit image, or `datasets-generator:pre-autodeploy`,
as `datasets-generator:latest`. Existing containers are unaffected. This image
rollback does not restore units or the deployment bootstrap. Commit-tagged images
and repository snapshots are retained; remove only identified obsolete dataset
artifacts when no longer needed, not unrelated images on a shared host.

### Operations and recovery

To run manually, use `sudo -A systemctl start datasets.service`.
If automatic deployment is not configured, pull the desired revision and repeat
the Docker build; subsequent runs use the new image. Check logs and GitHub Actions
if a run fails.

**GitHub backup:** Stop the Droplet timer with
`sudo -A systemctl stop datasets.timer` and wait for any active
`datasets.service` and its GitHub publication to finish. Resolve any pending
publication first. Then manually run `Generate and Upload Datasets` in GitHub
Actions and wait for it to finish before restarting the timer with
`sudo -A systemctl start datasets.timer`. This coordination is manual; never
run the backup while the Droplet job or its publication is active.

GitHub run-status checks retry transient failures (including HTTP 404, 429,
500, 502, 503, 504 and connection failures) up to five attempts, waiting 30
seconds between attempts unless GitHub supplies a valid `Retry-After` header
(seconds or an HTTP date). Other HTTP errors fail immediately. Dispatch is not
retried, to avoid starting duplicate publications. Monitoring stops after 45
minutes from dispatch confirmation, including retry waits; it does not cancel
the GitHub run. The pending marker and staging archive are preserved on timeout.

If publication fails or its status is unknown, `/var/lib/datasets/pending.json`
blocks further runs to avoid publishing out of order. Inspect the listed GitHub
run (or find the dispatch in Actions if there is no run ID). Wait until it is
finished. If it failed, resolve the issue or manually rerun `Publish datasets
from Droplet` with the recorded `site_key`. Confirm Pages and Evidence
succeeded, then remove the pending file and, if necessary, the recorded staging
object in Spaces before starting the service again. Staging objects from failed
runs are not deleted automatically. Do not clear the pending file while a
publication is still active.

To roll back fully, stop the timer, wait for the service and any publication to
finish, then use the manual GitHub workflow. Automatic GitHub runs would require
restoring its schedule or push trigger explicitly.

## Running Locally:
- Use Python 3.11
  - You can use a docker container to get the correct version of python: `docker run -it --rm --volume .:/app --workdir /app --volume ~/.prefect:/root/.prefect  python:3.11 bash`

- (Only for first time setup) Create a virtual environment: `python -m venv env`

- Enter your virtual environment: `source ./env/bin/activate`

- (Only for first time setup) Install dependencies `pip install -r requirements.txt`
  - Existing environments should rerun this command to receive dependency security updates.

- Ensure you have RolyPoly credentials
  - Use the `/set-password` command in the #commands channel of the Sprocket Discord server if you need to set a password
  - Can check and reset your password using the `/test-login` and `/update-password` commands respectively if you don't remember your password

- Configure Prefect to talk to Sprocket Prefect
  - `prefect config set PREFECT_API_URL="https://[discord username]:[rolypoly password]@prefect.spr.ocket.dev/api"`
  - Note that if you have special characters in your password you will need to URL encode them
    - For example, a `!` will become `%21`

- Test connection with: `prefect deployment ls`
  - There should be at least one item here

- Now you can test all runs with: `python ./src/flows/process-query-directory.py`
  - Check results of test run here: https://sprocket-public-datasets.nyc3.cdn.digitaloceanspaces.com/datasets/test/pages/index.html

## Dev database snapshots

- Create a dev snapshot from GitHub Actions by manually running `Create Dev Database Snapshot`. It uses the existing `PGPASS_CONTENT` and `AWS_CREDS_CONTENT` secrets, writes a timestamped PostgreSQL custom-format dump, and updates `dev-snapshots/postgres/latest.dump` in the datasets Spaces bucket.
- To import from Spaces, install the AWS CLI and provide Spaces credentials via your normal AWS environment or `--aws-creds-file`.
- Import the latest snapshot locally with Docker Postgres:
  - `scripts/import-dev-snapshot.sh --container datasets-postgres --dbname datasets --user postgres --clean --create-db`
- Or import into a local Postgres connection with `pg_restore` installed:
  - `scripts/import-dev-snapshot.sh --host localhost --port 5432 --dbname datasets --user postgres --clean --create-db`
