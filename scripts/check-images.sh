#!/usr/bin/env bash
# Every image reference in apps/*/compose.yaml must exist in its registry and
# have a linux/amd64 build. CI's `images` job runs exactly this, so a bump to a
# tag or digest that doesn't exist (or is arm-only) can never automerge.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

fail=0
for f in apps/*/compose.yaml; do
    # Captured first: in `done < <(...)` a failing docker compose would go unnoticed.
    refs=$(docker compose -f "$f" config --images --no-env-resolution | sort -u)
    if [[ -z $refs ]]; then
        echo "NO IMAGE ($f)"
        fail=1
        continue
    fi
    while read -r ref; do
        if ! manifest=$(docker buildx imagetools inspect --format '{{json .Manifest}}' "$ref" 2>&1); then
            echo "MISSING  $ref  ($f)"
            echo "$manifest" | sed 's/^/         /'
            fail=1
            continue
        fi
        if echo "$manifest" | jq -e '.manifests' >/dev/null; then
            # Multi-platform index.
            ok=$(echo "$manifest" | jq '[.manifests[].platform | select(.os == "linux" and .architecture == "amd64")] | length > 0')
        else
            # Single-platform manifest: the platform lives in the image config.
            ok=$(docker buildx imagetools inspect --format '{{json .Image}}' "$ref" | jq '.os == "linux" and .architecture == "amd64"')
        fi
        if [[ $ok == true ]]; then
            echo "ok       $ref"
        else
            echo "NO AMD64 $ref  ($f)"
            fail=1
        fi
    done <<<"$refs"
done

if [[ $fail -ne 0 ]]; then
    echo "image check failed" >&2
    exit 1
fi
printf '\nAll images resolve for linux/amd64.\n'
