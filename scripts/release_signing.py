"""Authorize a reviewed Termroom build on the private signer. CI only verifies."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REPOSITORY = "huhumanmaninganingansalamlam/termroom"
ARTIFACT = "python-package-distributions"
KEY = "termroom-release"


def run(*args: str) -> str:
    return subprocess.run(
        args, capture_output=True, text=True, check=True, timeout=90,
    ).stdout.strip()


def release_message(
    commit: str, version: str, run_id: str | None, packages: Path,
) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Expected a full commit SHA and a numeric Termroom version")
    record = {
        "schema": "termroom-release-v1", "repository": REPOSITORY, "commit": commit,
        "version": version, "target": "latest" if run_id is None else "pypi-ghcr-github",
    }
    if run_id is not None:
        if not re.fullmatch("[1-9][0-9]*", run_id):
            raise ValueError("Invalid candidate run ID")
        names = {f"termroom-{version}-py3-none-any.whl", f"termroom-{version}.tar.gz"}
        if {p.name for p in packages.iterdir()} != names:
            raise ValueError("Expected exactly the versioned wheel and source archive")
        digests = {}
        for name in sorted(names):
            path = packages / name
            if path.is_symlink() or not path.is_file() or not path.stat().st_size:
                raise ValueError("Expected regular, nonempty packages")
            with path.open("rb") as stream:
                digests[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        record.update(tag=f"v{version}", run=run_id, sha256=digests)
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()


def check_build(build: dict, commit: str, version: str, run_id: str) -> None:
    if (
        str(build["id"]) != run_id or build["head_sha"] != commit
        or build["head_branch"] != f"v{version}" or build["event"] != "push"
        or build["path"] != ".github/workflows/release.yml"
        or build["repository"]["full_name"] != REPOSITORY or build["conclusion"] != "success"
    ):
        raise ValueError("Expected a successful release.yml push for this tag and commit")


def public_key() -> Ed25519PublicKey:
    pin = os.environ.get("TERMROOM_RELEASE_PUBLIC_KEY", "")
    if not pin:
        raise ValueError("Set TERMROOM_RELEASE_PUBLIC_KEY to the approved public pin")
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(pin, validate=True))


def verify(key: Ed25519PublicKey, message: bytes, signature: str) -> None:
    if not re.fullmatch(r"(?:vault|bao):v[1-9][0-9]*:[A-Za-z0-9+/]{86}==", signature):
        raise ValueError("Expected an OpenBao Transit Ed25519 signature")
    key.verify(base64.b64decode(signature.split(":")[2], validate=True), message)


def sign(key: Ed25519PublicKey, message: bytes) -> str:
    url = urlsplit(os.environ.get("BAO_ADDR", ""))
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("Set BAO_ADDR to the HTTPS address of the private signer")
    if os.environ.get("BAO_SKIP_VERIFY", "").lower() not in ("", "false", "0"):
        raise ValueError("TLS verification must be enabled")
    signature = run(
        "bao", "write", "-field=signature", f"transit/sign/{KEY}",
        "input=" + base64.b64encode(message).decode(),
    )
    verify(key, message, signature)
    return signature


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check-host", "prepare", "sign", "verify"])
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--run", help="successful release build run ID")
    target.add_argument("--latest", action="store_true", help="Docker-only main update")
    parser.add_argument("--directory", type=Path, default=Path("release-review"))
    args = parser.parse_args()
    if args.action == "check-host":
        sign(public_key(), b"Termroom signer check\n" + secrets.token_bytes(32))
        print("Transit challenge verified against the pinned key")
        return
    if not (args.latest or args.run):
        parser.error("choose --run ID or --latest")
    if not args.latest and not re.fullmatch(r"[1-9][0-9]*", args.run):
        parser.error("invalid run ID")
    commit = run("git", "rev-parse", "HEAD")
    version = tomllib.loads(run("git", "show", "HEAD:pyproject.toml"))["project"]["version"]
    ref = "refs/heads/main" if args.latest else f"refs/tags/v{version}"
    if args.action == "verify" and (
        os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
        or os.environ.get("GITHUB_REF") != ref or os.environ.get("GITHUB_SHA") != commit
    ):
        raise ValueError("Workflow repository, ref or commit differs from the release")
    if args.run:
        build = json.loads(run("gh", "api", f"repos/{REPOSITORY}/actions/runs/{args.run}"))
        check_build(build, commit, version, args.run)
        if args.action != "sign":
            if args.directory.exists():
                raise ValueError("Use a new review directory")
            run("gh", "run", "download", args.run, "--repo", REPOSITORY,
                "--name", ARTIFACT, "--dir", str(args.directory / "dist"))
    message = release_message(commit, version, args.run, args.directory / "dist")
    if args.action == "prepare":
        print(message.decode(), end="")
    elif args.action == "sign":
        print(message.decode(), end="", file=sys.stderr)
        print(sign(public_key(), message))
    else:
        signature = os.environ.get("TERMROOM_RELEASE_SIGNATURE", "")
        verify(public_key(), message, signature)
        approval = args.directory / "approval"
        approval.mkdir(parents=True)
        (approval / "termroom-release.json").write_bytes(message)
        (approval / "termroom-release.sig").write_text(signature + "\n")
        print(f"Verified {ref} at {commit}")


if __name__ == "__main__":
    try:
        main()
    except InvalidSignature:
        sys.exit("Signature does not match the approved key and this exact release")
    except (OSError, subprocess.SubprocessError, KeyError, ValueError) as error:
        sys.exit(f"Release authorization failed: {error}")
