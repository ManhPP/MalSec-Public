"""Deploy only the image digests in an externally approved release manifest."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
IMAGE_VARIABLES = {
    "db": "DB_IMAGE_DIGEST",
    "backend": "BACKEND_IMAGE_DIGEST",
    "frontend": "FRONTEND_IMAGE_DIGEST",
    "guacd": "GUACD_IMAGE_DIGEST",
    "guacamole": "GUACAMOLE_IMAGE_DIGEST",
}


def run(command, env=None):
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True)
    if result.returncode:
        # Compose output can contain interpolated secrets. Do not echo it.
        raise ValueError(f"Command failed: {command[0]} (exit {result.returncode})")
    return result.stdout.strip()


def validate_release(release, requested):
    revision = release.get("source_revision", "")
    images = release.get("images", {})
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Release must specify an approved source commit")
    if set(images) != set(IMAGE_VARIABLES):
        raise ValueError("Release must specify exactly the five production services")
    for service, ref in images.items():
        if not isinstance(ref, str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", ref):
            raise ValueError(f"Invalid image digest: {service}")
    for item in requested:
        service, separator, ref = item.partition("=")
        if not separator or images.get(service) != ref:
            raise ValueError(f"Requested image is not approved: {service}")
    return revision, images


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--image", action="append", default=[], metavar="SERVICE=REFERENCE")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    revision, images = validate_release(json.loads(args.release.read_text()), args.image)
    if run(["git", "rev-parse", "HEAD"]) != revision:
        raise ValueError("Checkout does not match the approved source commit")
    if run(["git", "status", "--porcelain", "--untracked-files=no"]):
        raise ValueError("Tracked files must match the approved source commit")

    env = os.environ.copy()
    for service, variable in IMAGE_VARIABLES.items():
        env[variable] = images[service].split("@sha256:")[1]
    compose = ["docker", "compose", "--env-file", str(args.env_file.resolve()),
               "-f", str(ROOT / "docker-compose.yml")]
    config = json.loads(run(compose + ["config", "--format", "json"], env))
    actual = {service: value.get("image") for service, value in config["services"].items()}
    if actual != images:
        raise ValueError("Compose images differ from the approved release")
    print(f"Validated release {revision}")
    if args.check_only:
        return

    run(compose + ["pull"], env)
    expected_ids = {}
    for service, ref in images.items():
        info = json.loads(run(["docker", "image", "inspect", ref]))[0]
        digest = ref.split("@")[1]
        if not any(value.endswith("@" + digest) for value in info.get("RepoDigests", [])):
            raise ValueError(f"Pulled digest does not match: {service}")
        expected_ids[service] = info["Id"]
    run(compose + ["up", "-d", "--no-build", "--pull", "never"], env)
    for service, ref in images.items():
        container = run(compose + ["ps", "-q", service], env)
        if not container:
            raise ValueError(f"Service is not running: {service}")
        info = json.loads(run(["docker", "inspect", container]))[0]
        if (info["Image"] != expected_ids[service] or info["Config"]["Image"] != ref
                or not info["State"]["Running"]):
            raise ValueError(f"Running artifact does not match: {service}")
    print("Running images match the approved release")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise SystemExit(f"Deployment blocked: {exc}")
