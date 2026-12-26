#!/usr/bin/env bash
# Tests for report-cves.sh with a fake `gh`: every urgent CVE gets a comment, exactly one,
# even if GitHub fails in between. lint.sh runs this.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export WORK=$work PATH="$work/bin:$PATH"

# The fake keeps the issue's body in $WORK/issue and one line per comment in $WORK/comments.
# `gh issue <command>` fails if $WORK/broken has that command.
mkdir "$work/bin"
cat >"$work/bin/gh" <<'GH'
#!/usr/bin/env bash
set -euo pipefail
if [[ -e $WORK/broken && $2 == "$(cat "$WORK/broken")" ]]; then exit 1; fi
if [[ $1 == api ]]; then
    if [[ ! -e $WORK/issue ]]; then echo '[]'; exit; fi
    jq -Rs '[{number: 1, title: "Container image CVEs", state: "open", body: .}]' "$WORK/issue"
    exit
fi
arg() { while [[ $1 != "$name" ]]; do shift; done; printf '%s\n' "$2"; }
case $2 in
    create) name=--body-file; cp "$(arg "$@")" "$WORK/issue"; echo https://github.com/o/r/issues/1 ;;
    edit) name=--body-file; cp "$(arg "$@")" "$WORK/issue" ;;
    comment) name=--body; arg "$@" >>"$WORK/comments" ;;
    *) echo "the fake gh doesn't know: $*" >&2; exit 1 ;;
esac
GH
chmod +x "$work/bin/gh"

# run <ok|fails> <images that couldn't be scanned> [<CVE>@<image> ...]
run() {
    local want=$1 failed=$2 got=ok
    shift 2
    jq -n --arg failed "$failed" '{failed: ($failed | split(" ")), findings: [$ARGS.positional[] | split("@") | {
        id: .[0], image: .[1], package: "p", version: "1", fixed: "2", others: 0,
        epss: 0.5, exploited: false, urgent: true}]}' --args "$@" >"$work/findings.json"
    scripts/report-cves.sh "$work/findings.json" >"$work/out" 2>&1 || got=fails
    [[ $got == "$want" ]] || { cat "$work/out"; echo "FAIL: $name: the script should have been: $want" >&2; exit 1; }
}
# comments <expected number>
comments() {
    local n=0
    if [[ -e $work/comments ]]; then n=$(wc -l <"$work/comments"); fi
    [[ $n -eq $1 ]] || { echo "FAIL: $name: $((n)) comments instead of $1" >&2; exit 1; }
}
case_() { name=$1; rm -f "$work"/{issue,comments,broken}; }

case_ "a CVE is announced once"
run ok "" CVE-1@app:v1; comments 1
run ok "" CVE-1@app:v1; comments 1

case_ "a version bump that doesn't fix it is no news"
run ok "" CVE-1@app:v1
run ok "" CVE-1@app:v2; comments 1

case_ "the same CVE in another image is news"
run ok "" CVE-1@app:v1
run ok "" CVE-1@app:v1 CVE-1@other:v1; comments 2

case_ "a CVE that comes back is news"
run ok "" CVE-1@app:v1
run ok ""; comments 1
run ok "" CVE-1@app:v1; comments 2

case_ "a failed comment is sent by the next run, also for a new issue"
echo comment >"$work/broken"
run fails "" CVE-1@app:v1; comments 0
run fails "" CVE-1@app:v1; comments 0
rm "$work/broken"
run ok "" CVE-1@app:v1; comments 1
run ok "" CVE-1@app:v1; comments 1

case_ "an image that couldn't be scanned isn't news when it can be again"
run ok "" CVE-1@app:v1 CVE-2@other:v1; comments 1
run ok app:v1 CVE-2@other:v1; comments 1
grep -q 'Not scanned this time.*`app:v1`' "$work/issue" || { echo "FAIL: $name: not in the issue" >&2; exit 1; }
run ok "" CVE-1@app:v1 CVE-2@other:v1; comments 1

echo "report-cves.sh: all cases passed"
