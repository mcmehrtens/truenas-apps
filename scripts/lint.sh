#!/usr/bin/env bash
# Static checks. CI's `lint` job runs exactly this; so does the pre-push hook.
# Every tool runs from a digest-pinned image that Renovate keeps current.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

# renovate: datasource=docker depName=koalaman/shellcheck
SHELLCHECK_IMAGE="koalaman/shellcheck:v0.12.0@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149"
# renovate: datasource=docker depName=rhysd/actionlint
ACTIONLINT_IMAGE="rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667"
# zizmor's own image is on ghcr.io, which gives Renovate no release dates, so the
# cooldown can't apply to it. Install the pinned PyPI releases instead.
# renovate: datasource=docker depName=python
PYTHON_IMAGE="python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a"
# renovate: datasource=pypi depName=zizmor
ZIZMOR_VERSION="1.33.1"
# renovate: datasource=pypi depName=ruff
RUFF_VERSION="0.17.8"

step() { printf '\n==> %s\n' "$*"; }
run_in() { docker run --rm -v "$PWD:/repo:ro" -w /repo "$@"; }
pip_env=(-e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PIP_ROOT_USER_ACTION=ignore)

step "shellcheck"
git ls-files -z '*.sh' '.githooks/*' | xargs -0 docker run --rm -v "$PWD:/repo:ro" -w /repo "$SHELLCHECK_IMAGE" --severity=warning

step "actionlint"
run_in "$ACTIONLINT_IMAGE" -color=false

# CI passes a read-only GH_TOKEN, which turns on zizmor's online checks: above all, that
# each pinned SHA really belongs to the action's repo and not to a fork of it, and that no
# action has a published vulnerability (Dependabot doesn't alert on SHA-pinned actions).
# Local runs stay offline, so your own GitHub token isn't handed to a tool.
step "zizmor (workflow security)"
zizmor_args="--offline"
if [[ -n ${GITHUB_ACTIONS:-} ]]; then zizmor_args="--format=github"; fi
run_in ${GITHUB_ACTIONS:+-e GH_TOKEN} "${pip_env[@]}" "$PYTHON_IMAGE" \
    sh -c "pip install -q --no-cache-dir zizmor==$ZIZMOR_VERSION && zizmor $zizmor_args .github/workflows"

step "ruff (host/ must run on the NAS's Python 3.11; router/ has its own ruff.toml)"
run_in "${pip_env[@]}" -e RUFF_CACHE_DIR=/tmp/ruff "$PYTHON_IMAGE" \
    sh -c "pip install -q --no-cache-dir ruff==$RUFF_VERSION && ruff check --target-version py311 host scripts && ruff format --check --target-version py311 host scripts && ruff check router && ruff format --check router"

step "report-cves.sh"
scripts/test-report-cves.sh

step "JSON parses"
git ls-files -z '*.json' | xargs -0 python3 -c 'import json, sys; [json.load(open(f)) for f in sys.argv[1:]]'

# With the image that the renovate workflow runs, so with the version that will read it. Not
# --strict: that also fails when Renovate would just write an option differently, and so
# could block the update of Renovate itself.
step "renovate.json is valid"
renovate_image=$(sed -n 's/^ *renovate-image: //p' .github/workflows/renovate.yaml)
run_in --entrypoint renovate-config-validator "${renovate_image:?not found in renovate.yaml}"

step "compose files"
# The env_files are absolute paths on the NAS (/mnt/tank/apps/...), so don't resolve them.
for f in apps/*/compose.yaml; do
    echo "$f"
    docker compose -f "$f" config --quiet --no-env-resolution
    # Every image must be a literal: TrueNAS has no .env for interpolation, and
    # Renovate can't read ${VAR:-default} tags.
    # Capture first: piping into grep -q races under pipefail (SC2337), and a
    # failing docker compose now stops the lint instead of passing silently.
    images=$(docker compose -f "$f" config --no-interpolate --no-env-resolution --images)
    if [[ $images == *'$'* ]]; then
        echo "  image uses \${...} interpolation -- write the tag out" >&2
        exit 1
    fi
done

step "compose hardening"
scripts/check-hardening.py apps/*/compose.yaml

printf '\nAll lint checks passed.\n'
