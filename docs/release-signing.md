# Release approval

An ordinary Git tag builds a candidate. Publishing requires a separate
approval from the private signing host. Running Termroom, testing pull requests
and building candidates do not use OpenBao.

## Trust setup

Use a dedicated, non-exportable, non-derived Ed25519 key named
`termroom-release` on the OpenBao `transit` mount, with plaintext backup
disabled. The release identity only needs `update` on
`transit/sign/termroom-release`. Keep the key, authentication and service
address on the signing host. Do not reuse another project's identity.

An operator checks the key metadata and independently confirms the active
version's base64 public key (32 bytes when decoded). Pin this value on the
signing host and in the repository Actions **variable** named
`TERMROOM_RELEASE_PUBLIC_KEY`. After rotation review the new fingerprint,
update both pins and keep the old public key for historical verification.
Protect tags, main, workflow changes, publishing environments and pin updates.
An approval check in an editable workflow cannot protect against its replacement.

Use a reviewed checkout, Python 3.12+ with the project's locked dependencies,
`gh` with access to the release build and the authenticated `bao` CLI.
Set `BAO_ADDR` to the private HTTPS endpoint and use the trusted CA and
namespace for that service. Authenticate through the host's normal process.
Before a release, compare the existing local pin to the GitHub variable.
The challenge below signs random test bytes and publishes nothing.

```bash
set -euo pipefail
test -n "$TERMROOM_RELEASE_PUBLIC_KEY"
test "$(gh variable get TERMROOM_RELEASE_PUBLIC_KEY)" = "$TERMROOM_RELEASE_PUBLIC_KEY"
uv run --frozen python scripts/release_signing.py check-host
```

## Publish a reviewed tag

Use a new immutable version tag containing this workflow, after the workflow
has reached the default branch. The successful push run must have tested and
built that exact commit. Start in a clean checkout of the same tag. Set
`RUN` to that candidate's numeric Actions run ID. Use a fresh private review
directory, outside the checkout. Keep the review and signing commands in
the same shell.

```bash
set -euo pipefail
TAG=$(git describe --exact-match --tags HEAD)
review=$(mktemp -d)
uv run --frozen python scripts/release_signing.py prepare --run "$RUN" --directory "$review/candidate"
```

Review the commit, package version, workflow result, exact wheel and sdist,
their paths under `$review/candidate/dist`, and the printed SHA-256 values.
Do not run downloaded code on a signing host. After release approval, use
the following commands. The signature is public.

```bash
signature=$(uv run --frozen python scripts/release_signing.py sign --run "$RUN" --directory "$review/candidate")
gh workflow run release.yml --ref "$TAG" -f build_run="$RUN" -f signature="$signature"
```

CI checks the source run against GitHub and independently downloads and
hashes the two files. It verifies the signature before the PyPI job can run.
The downstream jobs receive the verified files by immutable artifact ID.
GHCR publication waits for both PyPI digests to match. The GitHub release
carries `termroom-release.json` and `termroom-release.sig`. Check all three
destinations and record the resulting image digest separately.

The signature covers the repository, purpose, commit, version, tag, run ID
and both package hashes. Container provenance and SBOM remain separate
build evidence. This signature does not attest to the final OCI digest.
Existing historical releases retain their original verification method.

## Docker-only latest

A matching push to main runs smoke tests. For a Docker-only publication
review main at the exact desired commit and the PyPI version it installs.
The dedicated approval binds the commit, version and latest-only purpose.
It cannot publish versioned Python packages. A changed main requires review
of the new commit.

```bash
set -euo pipefail
uv run --frozen python scripts/release_signing.py prepare --latest
# Only after reviewing the printed record and the Docker changes
signature=$(uv run --frozen python scripts/release_signing.py sign --latest)
gh workflow run container-latest.yml --ref main -f signature="$signature"
```

## Verify and recover

From a reviewed checkout with the historical public pin, check the downloaded
release pair using the original JSON bytes, including the final newline.

```bash
uv run --frozen python - <<'PY'
from pathlib import Path
from scripts.release_signing import public_key, verify

verify(public_key(), Path("termroom-release.json").read_bytes(),
       Path("termroom-release.sig").read_text().strip())
print("Manifest signature verified")
PY
```

Compare both downloaded package hashes and the tag's commit to that record.
If a pin, run or digest check fails, stop publication and review the mismatch.
If a later step fails, inspect existing PyPI files, GHCR tags and GitHub
assets before retrying the same verified publication. Rebuilding can change
the hashes. Never move a tag or replace a published version to force a retry.
An expired build artifact requires a newly reviewed candidate.
