#!/usr/bin/env bash
# Look for known vulnerabilities in every image in apps/*/compose.yaml (and in any other
# compose files given) and write the ones worth knowing about to a JSON file: those with a
# fix that are Critical, known to be exploited, or likely to be soon (EPSS: the chance of an
# attack in the next 30 days). Everything else is noise here: the images carry thousands of
# findings, nearly all of them in parts the app never uses. Findings that are wrong are
# listed in scripts/grype.yaml and left out too.
#
# If an image can't be scanned, the file still gets the findings of the others and the
# image's name, but the script fails.
#
#   scripts/scan-images.sh <findings.json> [compose.yaml ...]
set -euo pipefail

out="${1:?usage: $0 <findings.json> [compose.yaml ...]}"
shift
cd "$(git rev-parse --show-toplevel)"

# renovate: datasource=docker depName=docker.io/anchore/grype
GRYPE_IMAGE="docker.io/anchore/grype:v0.124.0@sha256:4a04a5aa499cf7b31034a7a64adc098d642ab35b76535db878503dfacf8e9a77"
EPSS_URGENT=0.1

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# The database lives in a volume, so that one download serves every scan.
db="grype-db-$$"
docker volume create "$db" >/dev/null
trap 'rm -rf "$work"; docker volume rm -f "$db" >/dev/null' EXIT
grype() {
    docker run --rm -v "$db:/db" -v "$PWD/scripts/grype.yaml:/grype.yaml:ro" \
        -e GRYPE_CONFIG=/grype.yaml -e GRYPE_DB_CACHE_DIR=/db -e GRYPE_CHECK_FOR_APP_UPDATE=false \
        -e GRYPE_DB_AUTO_UPDATE=false "$GRYPE_IMAGE" "$@" </dev/null
}
grype db update

# scan <image>: tries three times, because a registry can fail for a moment. Prints Grype's
# messages only if a try fails.
scan() {
    local try
    for try in 1 2 3; do
        if [[ $try -gt 1 ]]; then sleep $((try * 15)); fi
        if grype "registry:$1" --platform linux/amd64 -o json >"$work/scan.json" 2>"$work/log" &&
            [[ -s $work/scan.json ]]; then
            return 0
        fi
        echo "try $try failed: $1"
        tail -n 15 "$work/log" | sed 's/^/         /'
    done
    return 1
}

for f in apps/*/compose.yaml "$@"; do
    docker compose -f "$f" config --images --no-env-resolution
done | sort -u >"$work/images"
[[ -s $work/images ]] || { echo "no images found" >&2; exit 1; }

# Only by our own rules: Grype has a built-in one, for kernel headers.
ignored='[.ignoredMatches[]? | select(any(.appliedIgnoreRules[]; .vulnerability // "" != ""))] | length'
touch "$work/all.json" "$work/failed"
while read -r ref; do
    if ! scan "$ref"; then
        echo "FAILED   $ref"
        echo "${ref%%@*}" >>"$work/failed"
        continue
    fi
    jq --arg image "${ref%%@*}" --argjson urgent "$EPSS_URGENT" '
        # Names and versions come from inside the images: keep them from being markup.
        def clean: tostring | gsub("[^A-Za-z0-9@/._+:~,-]"; "?") | .[:80];
        [.matches[]
         | select(.vulnerability.fix.state == "fixed")
         | ([.vulnerability] + (.relatedVulnerabilities // [])) as $all
         | {
             image: ($image | clean),
             id: (([$all[].id | select(startswith("CVE-"))] + [.vulnerability.id])[0] | clean),
             package: (.artifact.name | clean),
             version: (.artifact.version | clean),
             fixed: (.vulnerability.fix.versions | join(",") | clean),
             severity: .vulnerability.severity,
             epss: ([$all[].epss[]?.epss] | max // 0),
             exploited: any($all[]; (.knownExploited // []) | length > 0)
           }
         | .urgent = (.exploited or .epss >= $urgent)
         | select(.urgent or .severity == "Critical")]
        # One line per CVE, even if it is in several packages of the image.
        | group_by(.id)
        | map((sort_by(-.epss, .package) | .[0]) + {others: (map(.package) | unique | length - 1)})' "$work/scan.json" >"$work/found.json"
    echo "scanned  $ref: $(jq length "$work/found.json") to report, $(jq "$ignored" "$work/scan.json") ignored"
    cat "$work/found.json" >>"$work/all.json"
done <"$work/images"

jq -s --rawfile failed "$work/failed" '{
    failed: ($failed | split("\n") | map(select(. != ""))),
    findings: (add // [] | sort_by([(.urgent | not), -.epss, .image, .id, .package]))
}' "$work/all.json" >"$out"
jq -r '"\(.findings | length) findings, \(.findings | map(select(.urgent)) | length) of them urgent"' "$out"
if [[ -s $work/failed ]]; then
    echo "some images could not be scanned" >&2
    exit 1
fi
