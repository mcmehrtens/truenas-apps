#!/usr/bin/env bash
# Put the findings of scan-images.sh in one GitHub issue, rewritten on every run like
# Renovate's dashboard. Editing an issue sends no email; a comment does, so there is one
# only when an urgent CVE is new. Needs GH_TOKEN (issues: write) and GH_REPO.
#
#   scripts/report-cves.sh <findings.json>
set -euo pipefail

findings="${1:?usage: $0 <findings.json>}"
title="Container image CVEs"
assignee=mcmehrtens
body=$(mktemp)
trap 'rm -f "$body"' EXIT
[[ -s $findings ]] || { echo "no findings: the scan didn't get that far" >&2; exit 1; }

table() {
    jq -r "[.findings[] | select($1)] | if length == 0 then \"None.\" else
        \"| CVE | Image | Package | Fixed in | Chance of attack |\", \"| - | - | - | - | - |\",
        (.[] | \"| \`\(.id)\` | \`\(.image)\` | \`\(.package)\` \`\(.version)\`\(if .others > 0 then \" and \(.others) more\" else \"\" end) | \`\(.fixed)\` | \(if .exploited then \"**being exploited**\" else \"\(.epss * 1000 | round / 10)%\" end) |\")
        end" "$findings"
}

# Not `gh issue list --app github-actions`: that finds nothing, and so every run would
# create another issue.
issue=$(gh api 'repos/{owner}/{repo}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100' |
    jq --arg title "$title" '[.[] | select(.title == $title and .pull_request == null)] | max_by(.number) // empty')

# The issue's last line lists what has been announced, as <CVE>@<image without its tag>, so
# that a version bump that doesn't fix a CVE isn't news, but the same CVE in another image is.
#   new:  urgent, not announced yet
#   kept: announced, and still urgent (or its image couldn't be scanned this time)
announced=$(jq --argjson issue "${issue:-null}" '
    def repo: sub(":[^:/]*$"; "");
    ([.findings[] | select(.urgent) | "\(.id)@\(.image | repo)"] | unique) as $urgent
    | (.failed | map(repo)) as $failed
    | ($issue.body // "" | [capture("<!-- urgent: (?<ids>[^>]*) -->").ids // empty | splits(" +")] | map(select(. != ""))) as $known
    | {new: ($urgent - $known),
       kept: ($known | map(select(IN($urgent[]) or (sub("^[^@]*@"; "") | IN($failed[])))))}' "$findings")
new=$(jq -r '.new | map(sub("@"; " in ")) | join(", ")' <<<"$announced")

# write_body <jq filter for what to list as announced>
write_body() {
    cat >"$body" <<MD
Vulnerabilities in the images on \`main\` that have a fix, including the relay's (\`vps-relay\`). Updated daily by \`scripts/scan-images.sh\`.
$(jq -r 'if .failed == [] then "" else "\n**Not scanned this time, because the scan failed:** \(.failed | map("`\(.)`") | join(", ")). Their CVEs are missing below." end' "$findings")

Renovate installs fixed images by itself, usually within days, so there is normally nothing to do here. You get a comment (and so an email) only when something new appears under **Urgent**.

### Urgent

Known to be exploited, or a 10% or higher chance of an attack in the next 30 days ([EPSS](https://www.first.org/epss/)). Check whether a newer image is out. If there is none and the app is reachable from outside, consider stopping it.

$(table .urgent)

### Critical, but no sign of attacks

Often in a part the app never uses. These wait for the app's own next release.

$(table '.urgent | not')

<!-- urgent: $(jq -r "$1 | join(\" \")" <<<"$announced") -->
MD
}

write_body .kept
if [[ -z $issue ]]; then
    url=$(gh issue create --title "$title" --assignee "$assignee" --body-file "$body")
    number=${url##*/}
    echo "created issue #$number"
else
    number=$(jq .number <<<"$issue")
    gh issue edit "$number" --body-file "$body" >/dev/null
    echo "updated issue #$number"
fi
if [[ -n $new ]]; then
    if [[ $(jq -r '.state // "open"' <<<"${issue:-null}") == closed ]]; then gh issue reopen "$number"; fi
    gh issue comment "$number" --body "@$assignee new urgent CVEs: $new. Details are in the list above." >/dev/null
    echo "commented on: $new"
    # Only now, so that a comment that failed is sent by the next run.
    write_body '.kept + .new'
    gh issue edit "$number" --body-file "$body" >/dev/null
fi
