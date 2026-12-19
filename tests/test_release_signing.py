"""Behavioral checks for the release manifest and public verification path."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts import release_signing as release

COMMIT = "a" * 40
VERSION = "0.5.0"
RUN = "1234"


def make_packages(root: Path) -> Path:
    packages = root / "dist"
    packages.mkdir(parents=True)
    (packages / "termroom-0.5.0-py3-none-any.whl").write_bytes(b"reviewed wheel")
    (packages / "termroom-0.5.0.tar.gz").write_bytes(b"reviewed sdist")
    return packages


def signature(key: Ed25519PrivateKey, message: bytes) -> str:
    return "vault:v1:" + base64.b64encode(key.sign(message)).decode()


def test_message_binds_both_packages_source_run_and_destination(tmp_path: Path) -> None:
    packages = make_packages(tmp_path)
    key = Ed25519PrivateKey.generate()
    verify_key = key.public_key()
    message = release.release_message(COMMIT, VERSION, RUN, packages)
    signed = signature(key, message)
    release.verify(verify_key, message, signed)
    with pytest.raises(InvalidSignature):
        release.verify(Ed25519PrivateKey.generate().public_key(), message, signed)
    for other in (
        release.release_message("b" * 40, VERSION, RUN, packages),
        release.release_message(COMMIT, VERSION, "1235", packages),
        release.release_message(COMMIT, VERSION, None, packages),
    ):
        with pytest.raises(InvalidSignature):
            release.verify(verify_key, other, signed)
    for package in packages.iterdir():
        original = package.read_bytes()
        package.write_bytes(b"different bytes")
        with pytest.raises(InvalidSignature):
            changed = release.release_message(COMMIT, VERSION, RUN, packages)
            release.verify(verify_key, changed, signed)
        package.write_bytes(original)
    with pytest.raises(ValueError):
        release.verify(verify_key, message, "invalid")
    extra = packages / "unreviewed.whl"
    extra.touch()
    with pytest.raises(ValueError):
        release.release_message(COMMIT, VERSION, RUN, packages)
    extra.unlink()
    wheel = next(packages.glob("*.whl"))
    wheel.unlink()
    with pytest.raises(ValueError):
        release.release_message(COMMIT, VERSION, RUN, packages)
    wheel.symlink_to(next(packages.glob("*.gz")))
    with pytest.raises(ValueError):
        release.release_message(COMMIT, VERSION, RUN, packages)


def test_only_exact_tag_build_is_accepted() -> None:
    build = {
        "repository": {"full_name": release.REPOSITORY}, "event": "push", "id": int(RUN),
        "head_branch": "v0.5.0", "head_sha": COMMIT, "conclusion": "success",
        "path": ".github/workflows/release.yml",
    }
    release.check_build(build, COMMIT, VERSION, RUN)
    for field, other in {
        "repository": {"full_name": "unrelated/termroom"}, "event": "workflow_dispatch",
        "head_branch": "main", "head_sha": "f" * 40, "id": 1235,
        "conclusion": "failure", "path": ".github/workflows/ci.yml",
    }.items():
        with pytest.raises(ValueError):
            release.check_build({**build, field: other}, COMMIT, VERSION, RUN)


def test_missing_pin_and_unverified_transport_stop_before_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TERMROOM_RELEASE_PUBLIC_KEY", raising=False)
    with pytest.raises(ValueError, match="TERMROOM_RELEASE_PUBLIC_KEY"):
        release.public_key()
    key = Ed25519PrivateKey.generate().public_key()
    monkeypatch.setenv("BAO_ADDR", "http://localhost")
    with pytest.raises(ValueError, match="HTTPS"):
        release.sign(key, b"check")
    monkeypatch.setenv("BAO_ADDR", "https://example.invalid")
    monkeypatch.setenv("BAO_SKIP_VERIFY", "true")
    with pytest.raises(ValueError, match="TLS"):
        release.sign(key, b"check")


def test_latest_verification_needs_no_bao_or_github_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = Ed25519PrivateKey.generate()
    pin = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    monkeypatch.setenv("TERMROOM_RELEASE_PUBLIC_KEY", pin)
    monkeypatch.setenv("GITHUB_REPOSITORY", release.REPOSITORY)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_SHA", COMMIT)
    argv = ["signing", "verify", "--latest", "--directory", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)

    def only_git(*args: str) -> str:
        assert args[0] == "git"
        return COMMIT if args[1] == "rev-parse" else '[project]\nversion = "0.5.0"'

    monkeypatch.setattr(release, "run", only_git)
    message = release.release_message(COMMIT, VERSION, None, tmp_path)
    monkeypatch.setenv("TERMROOM_RELEASE_SIGNATURE", signature(key, message))
    monkeypatch.setenv("GITHUB_REF", "refs/heads/dev")
    with pytest.raises(ValueError):
        release.main()
    assert not (tmp_path / "approval").exists()
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    release.main()
    record = (tmp_path / "approval/termroom-release.json").read_bytes()
    assert record == message
    assert json.loads(record)["target"] == "latest"
