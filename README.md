# truenas-apps

The Docker Compose files for every custom app on the home NAS (TrueNAS SCALE
25.10), kept current by Renovate and deployed by the NAS itself. The apps stay
ordinary TrueNAS custom apps (visible and manageable in the Apps UI); this repo
is just where their YAML lives.

```
Renovate (GitHub Actions, daily + on every push to main)
  → PR bumping a tag/digest in apps/<app>/compose.yaml
  → CI: lint + every image exists for linux/amd64
  → patch/minor/digest: one PR, automerges once ≥1 day old · major: waits for review
main
  → NAS, 02:30 America/Chicago (TrueNAS cron job, root):
    host/deploy.py --run
      git pull → for each app whose live config ≠ git:
        app.update (same as editing the YAML in the UI) → wait healthy
        → test it through Traefik
        → unhealthy or not answering? re-apply the previous config, hold that config back
      → email (only if something happened) · ping Healthchecks.io (always)
  → every 10 min: host/deploy.py --probe → test every app, ping Healthchecks.io
```

Secrets are not in this repo. Each is a file under `/mnt/tank/apps/<app>/secrets/` on the
NAS that only the app's own user and NAS admins can read, mounted at `/run/secrets/`. They aren't in
environment variables, because Docker shows those to anything that may inspect containers.
Other settings that don't belong in a public repo are in `env_file`s next to them.
`host/secret-files.py` made these files from the old `env_file`s, and lists owner and mode.

## Layout

| Path | What |
| --- | --- |
| `apps/<app>/compose.yaml` | One TrueNAS custom app each; the directory name **is** the TrueNAS app name |
| `host/deploy.py` | Runs on the NAS: reconcile TrueNAS apps with `apps/` (system Python 3.11, uses the middleware's PyYAML) |
| `renovate.json` | Update policy (below) |
| `scripts/lint.sh`, `scripts/check-images.sh` | CI's two jobs; also the pre-push hook |

## Update policy

- **1-day cooldown** (`minimumReleaseAge`): some of these apps are on the public
  internet, so patches matter more than extra caution. Two exceptions:
  - `icloud-mcp` has none (Matt's own image; its dependencies already had theirs);
  - **GitHub Actions and Renovate itself wait 7 days.** They run with this repo's
    secrets and nobody reviews their bumps, so the wait gives others time to spot
    a malicious release.
- **Patch, minor and digest** bumps of everything share **one PR**, which
  automerges once CI is green; the NAS applies them that night, app by app (each
  one still rolls back on its own). An update that is still too young is left
  out of the PR; it doesn't hold the others up. The tools CI itself uses
  (`scripts/`) get their own PR, so a new linter version that fails CI can't
  hold back the apps' patches.
- **Review first** (PR labelled `needs-review`): every major, even a security fix
  (labelled `security`); **minors** of
  authentik (calendar-versioned, `2026.8` → `2026.10` carries migrations),
  Immich (minors have needed compose/env changes; patches haven't, v2.0.1 through
  v3.4.2), and `itzg/minecraft-server` (a new month reads as a minor). For
  Immich/authentik, run the `compose-diff` skill against the PR's target tag
  and fold any upstream compose changes into the same PR.
- **Minors of anything before 1.0** wait for review as well: they may break things.
- **Every agentgateway bump waits too, even a patch** (`needs-harness`). It's
  the MCP connector's auth gateway: the `icloud-mcp-maintenance` skill runs its
  gateway harness against the new tag before merging.
- **Release dates.** ghcr.io and cr.agentgateway.dev don't give Renovate
  release dates, so a cooldown could never pass for them. So:
  - authentik and Jellyfin come from their official Docker Hub images (same
    digests as ghcr);
  - Immich server/ML and agentgateway are tracked by their **GitHub releases**
    (regex managers in `renovate.json`). These are tag-only, without a digest,
    because a GitHub release has no image digest;
  - **Supporting images follow the app's release compose, never Renovate:**
    Immich's Postgres and Valkey and the major version of authentik's Postgres
    change only when that app's official compose changes them (on its manual
    minor bump, via compose-diff). One exception: authentik's compose asks for
    the floating tag `postgres:16-alpine`, so it never announces a Postgres
    patch. Renovate updates the digest of that tag.
- Jellyfin's date-stamped unstable tags are ignored.
- **An action's existing tag moving to another commit** waits for review. That is
  how tag hijacks look, and the 7-day wait can't catch it (the tag is dated by
  its original release). CI fails on it too: zizmor compares each pin with its
  version comment. Find out why it moved before merging.
- **An action with a published vulnerability** fails CI on every PR until it's
  updated (zizmor; Dependabot doesn't alert on SHA-pinned actions). To skip the
  7-day wait, tick the update in the Dependency Dashboard and run
  `gh workflow run renovate.yaml`.

**Is Renovate still running?** After each successful run the workflow pings the
[Healthchecks.io](https://healthchecks.io) check `truenas-apps-renovate` (period 1 day,
grace 1 day, because GitHub starts daily runs up to 22 h late), with the ping key in the
Actions secret `HEALTHCHECKS_PING_KEY`. The check goes down after two days of silence, or
at once if a PR that should merge itself has been open for more than two days. If no runs
are failing, look at the repo's **Actions tab**: GitHub can block a repo's workflows without
telling anyone, and only that page shows it.

**Urgent CVE?** Bump the tag in a PR, merge once CI passes, then deploy it now
(below) instead of waiting for the night.

**Known vulnerabilities:** `.github/workflows/cve-scan.yaml` scans every image on `main`
daily with [Grype](https://github.com/anchore/grype) and keeps the list in one issue,
*Container image CVEs*. It lists only CVEs that have a fix and are Critical, known to be
exploited, or 10% or more likely to be attacked in the next 30 days (EPSS); everything
else is noise (thousands of findings, nearly all in parts the apps never use). Findings that
are wrong, because the vulnerable code isn't in the image or is already patched, are listed
with the reason in `scripts/grype.yaml` and left out. You get an
email only when an exploited or likely-to-be-attacked one is new. It scans the relay's
images too (`compose.yaml` in `vps-relay`). The workflow pings the Healthchecks.io check
`truenas-apps-cve-scan` (period 1 day, grace 1 day), and reports a failure if an image
couldn't be scanned or the issue couldn't be updated.

## Running deploy.py

On the NAS (`ssh nas`), checkout at `/mnt/tank/apps/truenas-apps`:

```sh
D=/mnt/tank/apps/truenas-apps/host/deploy.py
python3 -I $D --dry-run              # what would change (any user)
python3 -I $D --dry-run immich       # just one app
python3 -I $D --status               # last run's result, held-back configs
sudo python3 -I $D --app immich      # deploy one app now (also retries a held-back config)
sudo python3 -I $D --probe           # test every app through Traefik now
sudo python3 -I $D --test-email
```

The nightly run is a TrueNAS cron job (System → Advanced → Cron Jobs,
`truenas-apps nightly deploy`). Starting that job with **Run Now** does a full
run immediately, as root.

What a run does, per app (others first, then `docker-proxy`, `traefik`,
`tailscale-nas`):

1. Compare `yaml.safe_load(apps/<app>/compose.yaml)` with `app.config <app>`.
   Equal: in sync, nothing to do.
2. Different: save the live config to
   `/mnt/tank/apps/truenas-apps-state/backups/`, then
   `app.update <app> {custom_compose_config_string}`.
3. Healthy means the app is `RUNNING`, every service's container is `running`
   (`healthy` if it has a healthcheck) on exactly the image git names, and it
   is still that way 30 s later. The run waits up to 10 min. Then the app must
   answer through Traefik (`PROBES` in `deploy.py`; for `traefik` and
   `docker-proxy`, every app must). A probe that already failed before the
   update doesn't count against it.
4. Not healthy: re-apply the saved config. That git config is then **held
   back** (in `state.json`) until the app's file changes in git again, or you
   run `--app`. The email includes the container logs.
5. Healthy: remove the images it replaced (never forced, so an image still
   used by any container stays).

- **Git wins.** A change made in the TrueNAS UI to a managed app is reverted
  that night, and the email says "UI drift reverted". Make changes here.
- **Deadline:** the 02:30 run starts no app after 03:40, so it stays clear of the
  04:00 router and vps-relay updates and UniFi's 04:15 reboot. Anything left waits
  until the next night.
- Apps installed in TrueNAS but not in `apps/` are left alone. A stopped or
  crashed app is left alone and reported. To stop an app for good, remove its
  directory from `apps/`, or the alert stays on and hides the next problem.
- **On-demand apps** (`ON_DEMAND` in `deploy.py`: `whoami`) are normally stopped. Start and
  stop them in the TrueNAS UI. Stopped is fine: no alert, and updates are saved without
  starting the app. The 10-minute probe skips them even while they run.
- Email goes to matthew@mehrtens.com through TrueNAS's mail settings
  (`homelab@mehrtens.com`). There's no email on quiet nights.
- Log: `/mnt/tank/apps/truenas-apps-state/deploy.log` (+ `.prev`).

### Alerts

Email needs the script to run and the mail login to work, so it can't report a run
that never happened. [Healthchecks.io](https://healthchecks.io) does: it alerts when a
check fails or goes quiet.

| Check (slug) | Schedule | Grace | Succeeds when |
| --- | --- | --- | --- |
| `nas-apps-deploy` | cron `30 2 * * *`, America/Chicago | 2 hours | `git pull` worked, every app is up on the version in git, nothing is held back, and any email was sent |
| `nas-apps-probe` | every 10 minutes | 20 minutes | every probe passes, except those of on-demand apps (or a deploy is running) |

A failed deploy alerts at once. A failed probe is only logged on the check, which
alerts when none has passed for 30 minutes, so a restart doesn't. The pings carry the
list of problems, never container logs.

Setup on the NAS, once:

```sh
# the ping key from the Healthchecks.io project's settings
sudo install -m 600 /dev/stdin /mnt/tank/apps/truenas-apps-state/healthchecks-ping-key
```

Paste the key, then press Enter and Ctrl-D. In System → Advanced → Cron Jobs, add
`python3 -I /mnt/tank/apps/truenas-apps/host/deploy.py --probe` as root, schedule
`5-59/10 * * * *`, with standard output hidden. Give `root` an email address (Credentials →
Users), because TrueNAS mails a cron job's errors to its user.

### Adding an app

Create it in the TrueNAS UI (Apps → Discover → Custom App → Install via YAML)
under the name you'll use here, add `apps/<name>/compose.yaml` with the same YAML
in a PR, and merge. Image tags must be literal (no `${VAR}`); lint enforces this.

### Rolling back

`git revert` the bump in a PR and merge; the next run (or `--app`) applies it.
A previous live config is also in `backups/` (JSON). To restore one by hand:
`midclt call -job app.update <app> "{\"custom_compose_config\": $(cat <file>)}"`.

## Security

`main` is applied as root on the NAS, and a compose file can mount anything.
So **who can change `main` is the security boundary**, same as vps-relay:

1. **Renovate app:** install the existing Renovate GitHub App on this repo
   (*Only select repositories*); add Actions secrets `RENOVATE_CLIENT_ID` and
   `RENOVATE_APP_PRIVATE_KEY`.
2. **General:** squash merging only; Allow auto-merge; always suggest updating
   PR branches; Automatically delete head branches; require sign-off on
   web-based commits; immutable releases. **Code security:** CodeQL default
   setup, Extended query suite.
3. **Ruleset `main`** (no bypass list): restrict deletions, block force pushes,
   linear history, signed commits, PR required (0 approvals, dismiss stale,
   conversation resolution, squash only), and required checks `lint` + `images`
   from GitHub Actions, with branches required to be up to date. CodeQL reports
   on PRs but doesn't gate merging: only what `scripts/lint.sh` and
   `scripts/check-images.sh` check (the same as the pre-push hook) may block a
   merge. **Ruleset
   `tags`:** all tags, creation/update/deletion blocked.
4. **Actions:** selected actions only, with SHA pinning required (the workflows pin
   exact commits, so the list only needs names). Allowlist exactly:
   `grep -rhoE 'uses: [^ ]+@' .github/workflows | cut -d' ' -f2 | sort -u | sed 's/$/*/'`.
   A PR that adds a new action ends in `startup_failure` until it's on the list.
   Workflow permissions: read; don't let Actions create or approve PRs. Fork PRs
   need approval.

The NAS pulls over HTTPS anonymously (public repo), so it has no credentials to
GitHub.

### Containers

Every service drops all capabilities, sets `no-new-privileges`, has a read-only root
filesystem and its own non-root user, rotates its log, and has memory and process limits.
`scripts/check-hardening.py` (part of `lint.sh`) fails when one doesn't. The few exceptions
are listed there with their reasons. Beyond that:

- **Databases have no route out:** they sit on `internal: true` networks with only their app.
- **Traefik reaches Docker through `docker-proxy`**, which allows only the calls that
  Traefik makes. If a Traefik update needs another one, its log says `blocked request`.
- **authentik's admin interface, and the API paths that can change code, are blocked** on
  the public entrypoint. The LAN and the tailnet still reach them.
- **Tailscale runs in userspace mode**, without root or `NET_ADMIN`. Its `state` folder must
  belong to the container's user. For full speed the host needs bigger UDP buffers: System →
  Advanced → Sysctl, `net.core.rmem_max` and `net.core.wmem_max`, both `7500000`.

## Notes

- `/mnt/tank/apps/authentik/docker-compose.yml` (Feb 2026) is a stale leftover.
  TrueNAS doesn't read it; the authentik app's config is `apps/authentik/compose.yaml`.
- Local checks: `scripts/lint.sh && scripts/check-images.sh` (needs Docker), or
  `git config core.hooksPath .githooks` to run them on every push.
