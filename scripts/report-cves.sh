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

table() {
    jq -r "[.[] | select($1)] | if length == 0 then \"None.\" else
        \"| CVE | Image | Package | Fixed in | Chance of attack |\", \"| - | - | - | - | - |\",
        (.[] | \"| \`\(.id)\` | \`\(.image)\` | \`\(.package)\` \`\(.version)\`\(if .others > 0 then \" and \(.others) more\" else \"\" end) | \`\(.fixed)\` | \(if .exploited then \"**being exploited**\" else \"\(.epss * 1000 | round / 10)%\" end) |\")
        end" "$findings"
}
urgent=$(jq -r '[.[] | select(.urgent) | .id] | unique | join(" ")' "$findings")

issue=$(gh issue list --state all --app github-actions --limit 100 --json number,title,state,body |
    jq --arg title "$title" '[.[] | select(.title == $title)] | max_by(.number) // empty')
known=$(jq -r '.body // "" | capture("<!-- urgent: (?<ids>[^>]*) -->").ids // ""' <<<"${issue:-null}")
new=$(comm -23 <(tr ' ' '\n' <<<"$urgent" | sort -u) <(tr ' ' '\n' <<<"$known" | sort -u) | sed '/^$/d')

cat >"$body" <<MD
Vulnerabilities in the images on \`main\` that have a fix. Updated daily by \`scripts/scan-images.sh\`.

Renovate installs fixed images by itself, usually within days, so there is normally nothing to do here. You get a comment (and so an email) only when something new appears under **Urgent**.

### Urgent

Known to be exploited, or a 10% or higher chance of an attack in the next 30 days ([EPSS](https://www.first.org/epss/)). Check whether a newer image is out. If there is none and the app is reachable from outside, consider stopping it.

$(table .urgent)

### Critical, but no sign of attacks

Often in a part the app never uses. These wait for the app's own next release.

$(table '.urgent | not')

<!-- urgent: $urgent -->
MD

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
    if [[ $(jq -r '.state // "OPEN"' <<<"${issue:-null}") == CLOSED ]]; then gh issue reopen "$number"; fi
    gh issue comment "$number" --body "@$assignee new urgent CVEs: $(xargs <<<"$new"). Details are in the list above." >/dev/null
    echo "commented on: $(xargs <<<"$new")"
fi
