import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import boto3
from dotenv import dotenv_values


ROOT = Path("/app")
SECRETS = Path("/run/secrets")
STATE = Path("/state")
REPO_API = "https://api.github.com/repos/SprocketBot/datasets"
STAGING_PREFIX = "dataset-site-staging"
PUBLICATION_TIMEOUT = 45 * 60
FRESHNESS_MANIFEST = ".dataset-freshness.json"


def spaces(credentials_file):
    values = dotenv_values(credentials_file)
    required = ("DO_REGION_NAME", "DO_ACCESS_KEY_ID", "DO_SECRET_ACCESS_KEY",
                "DO_ENDPOINT_URL", "S3_BUCKET_NAME")
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise ValueError(f"Missing Spaces settings: {', '.join(missing)}")
    client = boto3.client(
        "s3",
        region_name=values["DO_REGION_NAME"],
        aws_access_key_id=values["DO_ACCESS_KEY_ID"],
        aws_secret_access_key=values["DO_SECRET_ACCESS_KEY"],
        endpoint_url=values["DO_ENDPOINT_URL"],
    )
    return client, values["S3_BUCKET_NAME"]


def github_request(token, path, data=None, timeout=30):
    request = Request(
        REPO_API + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def publication_remaining(deadline, run_id):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(
            f"Publication monitoring timed out after 45 minutes for run {run_id}; "
            "the GitHub run was not cancelled; see the runbook"
        )
    return remaining


def github_run_status(token, run_id, deadline):
    for attempt in range(1, 6):
        remaining = publication_remaining(deadline, run_id)
        try:
            return github_request(token, f"/actions/runs/{run_id}", timeout=min(30, remaining))
        except (URLError, TimeoutError, ConnectionError) as error:
            if isinstance(error, HTTPError) and error.code not in (
                404, 429, 500, 502, 503, 504
            ):
                raise
            if attempt == 5:
                raise RuntimeError(
                    f"GitHub status check for run {run_id} failed after 5 attempts; "
                    "publication outcome is unknown; see the runbook"
                ) from error
            delay = 30
            retry_after = (
                error.headers.get("Retry-After")
                if isinstance(error, HTTPError) and error.headers is not None else None
            )
            if retry_after is not None:
                try:
                    if retry_after.strip().isdigit():
                        delay = int(retry_after)
                    else:
                        retry_at = parsedate_to_datetime(retry_after)
                        delay = max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    print(f"Invalid GitHub Retry-After header {retry_after!r}; using 30 seconds",
                          flush=True)
            delay = min(delay, publication_remaining(deadline, run_id))
            print(
                f"GitHub status check for run {run_id} failed "
                f"(attempt {attempt}/5): {error}; waiting up to {delay} seconds before retry",
                flush=True,
            )
            time.sleep(delay)


def write_freshness_manifest(output, site):
    files = {}
    for path in Path(output).rglob("*.parquet"):
        if path.name in files:
            raise ValueError(f"Duplicate dataset output name: {path.name}")
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        files[path.name] = digest.hexdigest()
    if not files:
        raise ValueError("No Parquet datasets were generated")
    (site / FRESHNESS_MANIFEST).write_text(json.dumps({"version": 1, "files": files}) + "\n")


def run():
    pending = STATE / "pending.json"
    if pending.exists():
        raise RuntimeError(f"Unresolved publication in {pending}; see the runbook")

    publish = os.environ.get("DATASETS_PUBLISH", "1")
    if publish not in ("0", "1"):
        raise ValueError("DATASETS_PUBLISH must be 0 or 1")
    token = ""
    if publish == "1":
        token = (SECRETS / "github-token").read_text().strip()
        if not token:
            raise ValueError("GitHub token is empty")
        STATE.mkdir(parents=True, exist_ok=True)

    credentials = SECRETS / "aws-creds"
    pgpass = SECRETS / "pgpass"
    if not pgpass.is_file() or not pgpass.read_text().strip():
        raise ValueError("PostgreSQL credentials file is missing or empty")
    client, bucket = spaces(credentials)
    with tempfile.TemporaryDirectory() as output:
        command = [
            "sql2csv", "--input-sql-dir", str(ROOT / "queries"),
            "--output-dir", output,
            "--pgsql-creds-file", str(pgpass),
            "--aws-creds-file", str(credentials),
        ]
        if os.environ.get("DATASETS_HTML_LOC"):
            command.extend(["--html-loc", os.environ["DATASETS_HTML_LOC"]])
        subprocess.run(command, check=True)
        site = Path(output) / "site"
        if not (site / "index.html").is_file():
            raise RuntimeError("Dataset generation did not produce site/index.html")
        if publish == "0":
            print("Generation completed; Pages publication was skipped", flush=True)
            return

        write_freshness_manifest(output, site)
        key = f"{STAGING_PREFIX}/{uuid.uuid4().hex}.tar.gz"
        archive = Path(output) / "site.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(site, arcname="site")
        client.upload_file(str(archive), bucket, key)
        pending.write_text(json.dumps({"bucket": bucket, "key": key}) + "\n")
        print(f"Site staged at s3://{bucket}/{key}", flush=True)
        result = github_request(token, "/actions/workflows/publish-datasets.yml/dispatches", {
            "ref": "main", "inputs": {"site_key": key}, "return_run_details": True,
        })
        run_id = result["workflow_run_id"]
        pending.write_text(json.dumps({"bucket": bucket, "key": key, "run_id": run_id}) + "\n")
        print(f"Publication started: {result['html_url']}", flush=True)
        deadline = time.monotonic() + PUBLICATION_TIMEOUT
        while True:
            status = github_run_status(token, run_id, deadline)
            remaining = publication_remaining(deadline, run_id)
            if status["status"] == "completed":
                if status["conclusion"] != "success":
                    raise RuntimeError(f"Publication failed: {status['conclusion']}")
                break
            time.sleep(min(30, remaining))
        client.delete_object(Bucket=bucket, Key=key)
        pending.unlink()
        print("Dataset publication completed", flush=True)


def download(key, credentials_file, destination):
    prefix, separator, filename = key.partition("/")
    if prefix != STAGING_PREFIX or not separator or not filename.endswith(".tar.gz"):
        raise ValueError("Invalid site staging key")
    identifier = filename.removesuffix(".tar.gz")
    if len(identifier) != 32 or any(c not in "0123456789abcdef" for c in identifier):
        raise ValueError("Invalid site staging key")
    client, bucket = spaces(credentials_file)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / "site.tar.gz"
        client.download_file(bucket, key, str(archive))
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                parts = Path(member.name).parts
                if (not parts or parts[0] != "site" or
                        any(part in (".", "..") for part in parts) or
                        not (member.isdir() or member.isfile())):
                    raise ValueError(f"Invalid archive member: {member.name}")
                target = destination.joinpath(*parts[1:])
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = tar.extractfile(member)
                    if source is None:
                        raise ValueError(f"Cannot read archive member: {member.name}")
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)


def main():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run")
    get = subparsers.add_parser("download")
    get.add_argument("--key", required=True)
    get.add_argument("--credentials-file", required=True)
    get.add_argument("--destination", required=True)
    args = parser.parse_args()
    if args.command == "run":
        run()
    else:
        download(args.key, args.credentials_file, args.destination)


if __name__ == "__main__":
    main()
