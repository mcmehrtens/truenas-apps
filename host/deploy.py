#!/usr/bin/env python3
"""Reconcile TrueNAS custom apps with apps/<name>/compose.yaml in this repo.

    deploy.py --run            nightly (TrueNAS cron, 02:30, root): git pull, then reconcile all
    deploy.py --dry-run [APP]  show what a run would change; changes nothing (any user)
    deploy.py --app APP        reconcile one app now, e.g. after merging a major (root)
    deploy.py --status         last run's result and per-app state (any user)
    deploy.py --probe          test every app through Traefik (TrueNAS cron, every 10 min, root)
    deploy.py --test-email     send a test email (root)

Run it with the system Python (it needs the middleware's PyYAML):
    sudo python3 -I /mnt/tank/apps/truenas-apps/host/deploy.py --app immich

An app whose live config differs from git is updated with `app.update` (the same
call as editing the YAML in the TrueNAS UI), then must come back healthy: app
RUNNING and every service's container `running` (healthy, if it has a
healthcheck) on the image git asks for, still so after a settle period, and it
must answer a real request through Traefik (PROBES). If not, the previous config
is re-applied and that exact git config is not retried by the nightly run until
it changes in git (`--app` retries it on demand).
Git is the source of truth: a change made in the UI is reverted and reported.
Email goes out only when something happened.

Healthchecks.io hears how every nightly run and every probe went, and alerts when
they fail or go quiet, so a run that never starts or dies halfway is noticed too.
Its ping key is in HC_KEY_FILE; without that file nothing is sent.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterable
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
APPS_DIR = REPO / "apps"
STATE_DIR = Path("/mnt/tank/apps/truenas-apps-state")
LOG = STATE_DIR / "deploy.log"
STATE_FILE = STATE_DIR / "state.json"
BACKUPS = STATE_DIR / "backups"
LOCK = STATE_DIR / "deploy.lock"
BACKUPS_KEPT = 5

MAIL_TO = ["matthew@mehrtens.com"]
# The nightly run must be finished before the 04:00 router / vps-relay updates
# (and UniFi's 04:15 reboot): no app is started after this time.
DEADLINE = dt.time(3, 40)
# Deployed last, in this order: the reverse proxy and remote access.
LAST = ["docker-proxy", "traefik", "tailscale-nas"]
# Normally stopped, and started by hand in the TrueNAS UI when needed: being STOPPED is no
# problem, and a new config is saved without starting the app.
ON_DEMAND = {"whoami"}

HEALTH_TIMEOUT = 600  # seconds for an app to become healthy (Immich ML is slow)
SETTLE = 30  # seconds it must then stay healthy
POLL = 10
JOB_TIMEOUT = 1800  # app.update includes image pulls
GIT_TIMEOUT = 300
LOCK_WAIT = 30  # a probe holds the lock for an instant; another deploy holds it for minutes

# Healthchecks.io: the project's ping key (root-only file, not in this public repo) and
# the slugs of the two checks.
HC_KEY_FILE = STATE_DIR / "healthchecks-ping-key"
HC_DEPLOY = "nas-apps-deploy"
HC_PROBE = "nas-apps-probe"

TRAEFIK_IP = "10.0.0.22"
CERT_DAYS = 14  # Traefik renews 30 days ahead, so fewer left means renewals are failing
PROBE_TIMEOUT = 180  # seconds for an updated app to answer through Traefik

ENV_LOCK_FD = "TRUENAS_APPS_LOCK_FD"
ENV_GIT_WARNING = "TRUENAS_APPS_GIT_WARNING"


# ---------------------------------------------------------------- output


class Tee:
    """Write to stdout and append to the log (when we can)."""

    def __init__(self) -> None:
        self.file = None

    def open_log(self) -> None:
        try:
            self.file = LOG.open("a", encoding="utf-8")
        except OSError:
            self.file = None

    def __call__(self, msg: str = "") -> None:
        print(msg, flush=True)
        if self.file:
            self.file.write(msg + "\n")
            self.file.flush()


out = Tee()


def log(msg: str) -> None:
    out(f"==> [{dt.datetime.now():%F %T}] {msg}")


# ---------------------------------------------------------------- Healthchecks.io


def ping(slug: str, action: str = "", body: str = "") -> None:
    """Report to a check: action "" = success, "start", "fail", or "log" (no state change).

    Never raises. A ping that can't be sent needs no handling here: Healthchecks.io
    alerts when a check goes quiet. `body` leaves the NAS, so no container logs in it."""
    try:
        key = HC_KEY_FILE.read_text().strip()
    except OSError:
        log(f"Healthchecks.io: no ping sent, can't read {HC_KEY_FILE}")
        return
    url = f"https://hc-ping.com/{key}/{slug}" + (f"/{action}" if action else "")
    error = ""
    for attempt in range(3):
        if attempt:
            time.sleep(5)
        try:
            with urllib.request.urlopen(url, data=body.encode()[:10_000], timeout=10):
                return
        except (OSError, ValueError, http.client.HTTPException) as e:
            # Only the type and HTTP status: the message could contain the URL, and so the key.
            error = f"{type(e).__name__} {getattr(e, 'code', '')}".strip()
    log(f"WARNING: could not ping Healthchecks.io check {slug} ({error})")


# ---------------------------------------------------------------- middleware


class MidError(RuntimeError):
    pass


def midclt_prefix() -> list[str]:
    """TrueNAS only lets *non-interactive* root use the middleware socket (cron,
    services). Root reached by `sudo` from an SSH login is authenticated as the
    `root` account, which has no roles, and is refused ("Not authenticated").
    So under sudo, talk to the middleware as the admin who ran sudo."""
    user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and user and user != "root":
        return ["/usr/sbin/runuser", "-u", user, "--"]
    return []


# midclt, but with the method's arguments read from stdin. TrueNAS 25.10's sudo (1.9.13p3)
# kills any command with an argument over 4096 bytes, and a compose file can be longer:
# https://github.com/sudo-project/sudo/issues/453
MIDCLT = """
import json, sys
from truenas_api_client import main
sys.argv += json.load(sys.stdin)
main()
"""


def midclt(method: str, *args, job: bool = False, timeout: int = 120):
    cmd = [*midclt_prefix(), sys.executable, "-I", "-c", MIDCLT, "call"]
    if job:
        cmd.append("--job")
    cmd.append(method)
    stdin = json.dumps([json.dumps(a) for a in args])
    try:
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise MidError(f"{method}: timed out after {timeout}s") from e
    if p.returncode != 0:
        err = (p.stderr or p.stdout).strip().splitlines()
        raise MidError(f"{method}: " + (" | ".join(err[-5:]) or f"exit {p.returncode}"))
    if job:
        return None  # -job also prints progress lines; the result isn't needed
    text = p.stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # midclt prints int/str results with print(), not json.dumps(): a bool
        # comes out as `True`, a string unquoted (app.image.delete returns True).
        return {"True": True, "False": False}.get(text, text)


def installed_apps() -> dict[str, dict]:
    rows = midclt("app.query", [], {"select": ["name", "state", "custom_app"]})
    return {r["name"]: r for r in rows}


def live_config(app: str) -> dict:
    return midclt("app.config", app)


# ---------------------------------------------------------------- state


def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        state = {}
    state.setdefault("deployed", {})
    state.setdefault("failed", {})
    state.setdefault("standing", [])
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE_FILE)


def config_hash(cfg: dict) -> str:
    canon = json.dumps(cfg, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def backup(app: str, cfg: dict) -> Path:
    BACKUPS.mkdir(mode=0o755, parents=True, exist_ok=True)
    path = BACKUPS / f"{app}-{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(cfg, indent=2) + "\n")
    for old in sorted(BACKUPS.glob(f"{app}-2*.json"))[:-BACKUPS_KEPT]:
        old.unlink()
    return path


# ---------------------------------------------------------------- compose helpers


def images(cfg: dict) -> dict[str, str]:
    return {svc: spec.get("image", "") for svc, spec in (cfg.get("services") or {}).items()}


def without_images(cfg: dict) -> dict:
    c = json.loads(json.dumps(cfg))
    for spec in (c.get("services") or {}).values():
        spec.pop("image", None)
    return c


def describe_change(old: dict, new: dict) -> list[str]:
    lines = []
    o, n = images(old), images(new)
    for svc in sorted(set(o) | set(n)):
        if o.get(svc) != n.get(svc):
            lines.append(f"{svc}: {o.get(svc) or '(none)'} -> {n.get(svc) or '(removed)'}")
    if without_images(old) != without_images(new):
        lines.append("compose changes besides images (see git log)")
    return lines


def split_ref(ref: str) -> tuple[str, str | None, str | None]:
    """'docker.io/library/x:tag@sha256:..' -> ('x', 'tag', 'sha256:..') as Docker names it."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = None
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)
    for prefix in ("docker.io/", "index.docker.io/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix) :]
    if ref.startswith("library/"):
        ref = ref[len("library/") :]
    return ref, tag, digest


def remove_images(refs: set[str]) -> None:
    """Delete images we just replaced. Never forced: one still used by any
    container (another app, a stopped app) is refused by Docker and kept."""
    if not refs:
        return
    try:
        inventory = midclt("app.image.query", [])
    except MidError as e:
        log(f"WARNING: could not list images: {e}")
        return
    for ref in sorted(refs):
        name, tag, digest = split_ref(ref)
        for img in inventory:
            if digest:
                match = f"{name}@{digest}" in (img.get("repo_digests") or [])
            else:
                match = f"{name}:{tag or 'latest'}" in (img.get("repo_tags") or [])
            if not match:
                continue
            try:
                midclt("app.image.delete", img["id"], {"force": False})
                log(f"removed old image {ref}")
            except MidError:
                log(f"kept old image {ref} (still used)")


# ---------------------------------------------------------------- health


def health(app: str, cfg: dict) -> tuple[bool, list[str]]:
    inst = midclt("app.get_instance", app)
    problems = []
    if inst.get("state") != "RUNNING":
        problems.append(f"app state {inst.get('state')}")
    details = (inst.get("active_workloads") or {}).get("container_details") or []
    for svc, image in images(cfg).items():
        mine = [c for c in details if c.get("service_name") == svc]
        if not mine:
            problems.append(f"{svc}: no container")
        for c in mine:
            if c.get("state") != "running":
                problems.append(f"{svc}: {c.get('state')}")
            if image and c.get("image") != image:
                problems.append(f"{svc}: runs {c.get('image')}, want {image}")
    return not problems, problems


def wait_healthy(app: str, cfg: dict) -> tuple[bool, list[str]]:
    deadline = time.monotonic() + HEALTH_TIMEOUT
    problems: list[str] = []
    while time.monotonic() < deadline:
        try:
            ok, problems = health(app, cfg)
            if ok:
                time.sleep(SETTLE)
                ok, problems = health(app, cfg)
                if ok:
                    return True, []
        except MidError as e:
            problems = [str(e)]
        time.sleep(POLL)
    return False, problems


def standing_problems(app: str, cfg: dict) -> list[str]:
    """What is wrong with an app that already matches git. Asked twice, so a container
    caught in the middle of a restart doesn't count."""
    ok, problems = health(app, cfg)
    if not ok:
        time.sleep(SETTLE)
        ok, problems = health(app, cfg)
    return [] if ok else problems


def container_logs(app: str) -> str:
    """Tail of every non-running container's log (needs root for docker)."""
    if os.geteuid() != 0:
        return ""
    chunks = []
    try:
        for c in midclt("app.get_instance", app)["active_workloads"]["container_details"]:
            if c.get("state") == "running":
                continue
            p = subprocess.run(
                ["docker", "logs", "--tail", "30", c["id"]], capture_output=True, text=True, timeout=30
            )
            chunks.append(f"--- {c.get('service_name')} ({c.get('state')})\n{(p.stdout + p.stderr).strip()}")
    except Exception as e:  # noqa: BLE001 -- runs just before a rollback, which must still happen
        chunks.append(f"(could not read the container logs: {type(e).__name__})")
    return "\n".join(chunks)


# ---------------------------------------------------------------- probes
#
# "Container running" doesn't prove that an app can be reached: a Traefik update can
# break routing while every container stays up. A probe is one real request per app; it
# returns None when all is well, else what's wrong.


def https_get(host: str, path: str, addr: str, port: int = 443, preamble: bytes = b"") -> tuple[int, float]:
    """GET https://host/path from the server at addr. Returns the HTTP status and how many
    days the certificate has left. An invalid certificate raises."""
    tls = ssl.create_default_context()
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection((addr, port), timeout=10) as raw:
        raw.sendall(preamble)
        with tls.wrap_socket(raw, server_hostname=host) as s:
            expires = ssl.cert_time_to_seconds(s.getpeercert()["notAfter"])
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            with s.makefile("rb") as f:
                status = int(f.readline(200).split()[1])
    return status, (expires - time.time()) / 86400


def probe_url(host: str, path: str, want: int, addr: str = TRAEFIK_IP, **kw) -> str | None:
    try:
        status, days = https_get(host, path, addr, **kw)
    except (OSError, ValueError, IndexError) as e:
        return f"{host}: {type(e).__name__}: {e}"
    if status != want:
        return f"{host}{path}: HTTP {status}, want {want}"
    if days < CERT_DAYS:
        return f"{host}: certificate expires in {days:.0f} days and wasn't renewed"
    return None


def probe_minecraft() -> str | None:
    """Ask for the server-list status. Connecting isn't enough: Traefik accepts the
    connection even when nothing is behind it."""
    host = b"mc.mehrtens.com"
    hello = b"\x00\x00" + bytes([len(host)]) + host + (25565).to_bytes(2, "big") + b"\x01"
    try:
        with socket.create_connection((TRAEFIK_IP, 25565), timeout=10) as s:
            s.sendall(bytes([len(hello)]) + hello + b"\x01\x00")
            answer = s.recv(16)
    except OSError as e:
        return f"minecraft: {type(e).__name__}: {e}"
    return None if len(answer) > 2 else "minecraft: no answer to a status request"


# What looking up or running something in a container can raise.
DOCKER_ERRORS = (MidError, OSError, subprocess.SubprocessError, ValueError, LookupError, StopIteration)


def why(e: BaseException) -> str:
    said = (getattr(e, "stderr", None) or "").strip().splitlines()
    return said[-1] if said else f"{type(e).__name__}: {e}"


def container_id(app: str, service: str) -> str:
    details = midclt("app.get_instance", app)["active_workloads"]["container_details"]
    return next(c["id"] for c in details if c.get("service_name") == service)


def docker(*args: str) -> str:
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30, check=True)
    return p.stdout


def probe_tailscale(app: str, service: str) -> str | None:
    try:
        cid = container_id(app, service)
        status = json.loads(docker("exec", cid, "tailscale", "status", "--json", "--peers=false"))
        online = status["Self"]["Online"]
    except DOCKER_ERRORS as e:
        return f"{service}: {why(e)}"
    return None if online else f"{service}: not connected to the tailnet"


def probe_mcp() -> str | None:
    """The public-mcp entrypoint takes the client's address from a PROXY header, which it
    only believes from inside Traefik's own network namespace. So ask from in there."""
    try:
        pid = int(docker("inspect", "-f", "{{.State.Pid}}", container_id("traefik", "traefik")))
        p = subprocess.run(
            ["nsenter", f"--net=/proc/{pid}/ns/net", sys.executable, "-I", __file__, "--probe-mcp-inside"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except DOCKER_ERRORS as e:
        return f"mcp: {why(e)}"
    return None if p.returncode == 0 else (p.stdout.strip() or f"mcp: exit {p.returncode}")


def probe_mcp_inside() -> str | None:
    """Metadata the gateway fetches from authentik: a 200 proves Traefik, gateway and authentik."""
    return probe_url(
        "mcp.mehrtens.com",
        "/.well-known/oauth-authorization-server/mcp",
        200,
        addr="127.0.0.1",
        port=8445,
        preamble=b"PROXY TCP4 160.79.104.10 127.0.0.1 40000 8445\r\n",  # an Anthropic address
    )


PROBES = {
    "authentik": lambda: probe_url("auth.mehrtens.com", "/-/health/ready/", 200),
    "icloud-mcp": probe_mcp,
    "immich": lambda: probe_url("photos.mehrtens.com", "/api/server/ping", 200),
    "jellyfin": lambda: probe_url("watch.mehrtens.com", "/health", 200),
    "minecraft": probe_minecraft,
    "tailscale-nas": lambda: probe_tailscale("tailscale-nas", "tailscale-nas"),
    "tailscale-traefik": lambda: probe_tailscale("traefik", "tailscale-traefik"),
    "whoami": lambda: probe_url("whoami.mehrtens.com", "/", 302),  # authentik's login page
}
# Every request goes through these, so an update to one has to keep all probes working.
SHARED = {"docker-proxy", "traefik"}


def probes_for(app: str) -> set[str]:
    return set(PROBES) if app in SHARED else {app} & set(PROBES)


def always_on() -> set[str]:
    return set(PROBES) - ON_DEMAND


def run_probes(names: Iterable[str]) -> dict[str, str]:
    """The probes that fail, and why."""
    return {n: problem for n in sorted(names) if (problem := PROBES[n]())}


def wait_probes(names: Iterable[str], timeout: int) -> dict[str, str]:
    """Retry failing probes until they pass or time is up; returns those that still fail."""
    deadline = time.monotonic() + timeout
    failing = run_probes(names)
    while failing and time.monotonic() < deadline:
        time.sleep(POLL)
        failing = run_probes(failing)
    return failing


# ---------------------------------------------------------------- reconcile


def ordered(apps: list[str]) -> list[str]:
    first = sorted(a for a in apps if a not in LAST)
    return first + [a for a in LAST if a in apps]


class Report:
    def __init__(self) -> None:
        self.deployed: list[str] = []
        self.failed: list[str] = []
        self.warnings: list[str] = []
        self.notes: list[str] = []  # worth a line in the email, but nothing is wrong
        self.details: list[str] = []
        # Down or held back, night after night: Healthchecks.io is told every time (it
        # alerts once), the email only mentions what wasn't already so last night.
        self.standing: list[str] = []
        self.standing_new: list[str] = []

    @property
    def eventful(self) -> bool:
        return bool(self.deployed or self.failed or self.warnings or self.notes or self.standing_new)

    @property
    def problems(self) -> list[str]:
        return [f"{app}: update failed" for app in self.failed] + self.warnings + self.standing


def deploy(app: str, text: str, desired: dict, live: dict, state: dict, rep: Report, kind: str):
    change = describe_change(live, desired)
    h = config_hash(desired)
    log(f"{app}: {kind} -- " + "; ".join(change))

    # Pull new images first. TrueNAS's update runs `compose up --force-recreate`,
    # which removes the running containers before a failed pull, leaving the app
    # STOPPED. A pull failure here leaves the app untouched, and isn't held back:
    # it may be a registry outage, so the next run simply tries again.
    for ref in sorted(set(images(desired).values()) - set(images(live).values())):
        try:
            midclt("app.image.pull", {"image": ref}, job=True, timeout=JOB_TIMEOUT)
        except MidError as e:
            log(f"{app}: could not pull {ref}; app left untouched -- {e}")
            rep.failed.append(app)
            rep.details.append(
                f"{app}: NOT UPDATED, could not pull {ref} ({e})\n  The app is untouched and still "
                "running the old config; the next run tries again."
            )
            return

    # Only probes that work now can show that the update broke something.
    names = probes_for(app)
    names -= set(run_probes(names))

    saved = backup(app, live)
    log(f"{app}: previous config saved to {saved}")

    error = None
    try:
        midclt("app.update", app, {"custom_compose_config_string": text}, job=True, timeout=JOB_TIMEOUT)
    except MidError as e:
        error = str(e)
    if error is None:
        ok, problems = wait_healthy(app, desired)
        if not ok:
            error = "not healthy after update: " + "; ".join(problems)
        elif broken := wait_probes(names, PROBE_TIMEOUT):
            error = "running, but doesn't answer after update: " + "; ".join(broken.values())

    if error is None:
        log(f"{app}: healthy")
        state["deployed"][app] = h
        state["failed"].pop(app, None)
        stored = live_config(app)
        if stored != desired:
            rep.warnings.append(
                f"{app}: TrueNAS stored a config different from git after the update; "
                "the next run would redeploy it. Check normalization."
            )
        rep.deployed.append(app)
        what = "UI drift reverted" if kind == "drift" else "updated"
        rep.details.append(f"{app}: {what}\n  " + "\n  ".join(change))
        # Cleanup only: a failure here must not turn a healthy update into a failure.
        try:
            remove_images(set(images(live).values()) - set(images(desired).values()))
        except Exception as e:  # noqa: BLE001
            rep.notes.append(f"{app}: updated, but removing its old images failed: {e}")
            log(f"{app}: WARNING: removing old images failed: {e}")
        return

    log(f"{app}: FAILED -- {error}")
    logs = container_logs(app)
    log(f"{app}: rolling back to the previous config")
    rollback = "rolled back, healthy again"
    try:
        midclt("app.update", app, {"custom_compose_config": live}, job=True, timeout=JOB_TIMEOUT)
        # app.update only runs `compose up` for an app that isn't STOPPED, and a
        # failed update can leave it STOPPED (containers already removed).
        if midclt("app.get_instance", app).get("state") == "STOPPED":
            log(f"{app}: app is STOPPED after the failed update; starting it")
            midclt("app.start", app, job=True, timeout=JOB_TIMEOUT)
        ok, problems = wait_healthy(app, live)
        if not ok:
            rollback = "ROLLBACK UNHEALTHY: " + "; ".join(problems)
        elif broken := wait_probes(names, PROBE_TIMEOUT):
            rollback = "rolled back, but it STILL doesn't answer: " + "; ".join(broken.values())
    except MidError as e:
        rollback = f"ROLLBACK FAILED: {e}"
    log(f"{app}: {rollback}")
    state["failed"][app] = {"hash": h, "when": f"{dt.datetime.now():%F %T}", "reason": error}
    rep.failed.append(app)
    rep.details.append(
        f"{app}: FAILED ({error})\n  {rollback}\n  attempted: "
        + "; ".join(change)
        + f"\n  previous config: {saved}"
        + (f"\n{logs}" if logs else "")
        + "\n  The nightly run won't retry this config until it changes in git;"
        + f" retry now with: deploy.py --app {app}"
    )


def save_stopped(app: str, text: str, desired: dict, live: dict, state: dict, rep: Report) -> None:
    """Give a stopped on-demand app its new config. TrueNAS doesn't start a STOPPED app when
    it's updated; the new image is pulled when the app is started."""
    change = describe_change(live, desired)
    log(f"{app}: stopped (on demand), saving its new config -- " + "; ".join(change))
    log(f"{app}: previous config saved to {backup(app, live)}")
    midclt("app.update", app, {"custom_compose_config_string": text}, job=True, timeout=JOB_TIMEOUT)
    state["deployed"][app] = config_hash(desired)
    state["failed"].pop(app, None)
    rep.deployed.append(app)
    rep.details.append(f"{app}: updated, still stopped\n  " + "\n  ".join(change))
    remove_images(set(images(live).values()) - set(images(desired).values()))


def reconcile(only: str | None, dry: bool, manual: bool, nightly: bool, rep: Report) -> None:
    state = load_state()
    installed = installed_apps()
    in_repo = sorted(p.name for p in APPS_DIR.iterdir() if (p / "compose.yaml").is_file())
    if only:
        if only not in in_repo:
            sys.exit(f"no apps/{only}/compose.yaml in {REPO}")
        in_repo = [only]
    else:
        for app in sorted(set(installed) - set(in_repo)):
            log(f"{app}: installed but not in git (left alone)")

    # Only a run that starts in the night window has a deadline: starting the
    # cron job by hand in the daytime (cronjob.run) should do the full run.
    stop_at = None
    now = dt.datetime.now()
    if nightly and not dry and now.time() < DEADLINE:
        stop_at = dt.datetime.combine(now.date(), DEADLINE)

    todo = ordered(in_repo)
    for i, app in enumerate(todo):
        if stop_at and dt.datetime.now() >= stop_at:
            rest = ", ".join(todo[i:])
            log(f"past {DEADLINE:%H:%M}: not starting {rest} (next run)")
            rep.warnings.append(f"ran out of time; still to check: {rest}")
            break
        if app not in installed:
            rep.warnings.append(f"{app}: in git but not installed in TrueNAS (create it in the UI first)")
            log(f"{app}: NOT INSTALLED")
            continue
        if not installed[app].get("custom_app"):
            rep.warnings.append(f"{app}: not a custom app; skipped")
            continue
        try:
            text = (APPS_DIR / app / "compose.yaml").read_text()
            desired = yaml.safe_load(text)
            live = live_config(app)
            h = config_hash(desired)
            resting = app in ON_DEMAND and installed[app].get("state") == "STOPPED"
            if desired == live:
                down = [] if resting else standing_problems(app, desired)
                note = ", stopped (on demand)" if resting else ""
                log(f"{app}: in sync{note}" + (f", but DOWN: {'; '.join(down)}" if down else ""))
                if down:
                    rep.standing.append(f"{app}: down, though nothing changed ({'; '.join(down)})")
                if not dry:
                    state["deployed"][app] = h
                    state["failed"].pop(app, None)
                continue
            kind = "drift" if state["deployed"].get(app) == h else "update"
            failed = state["failed"].get(app)
            if failed and failed.get("hash") == h and not manual:
                log(f"{app}: skipped -- this config failed on {failed.get('when')} ({failed.get('reason')})")
                rep.standing.append(f"{app}: held back on its old version since {failed.get('when')}")
                continue
            if dry:
                what = "would revert UI drift" if kind == "drift" else "would update"
                log(f"{app}: {what}\n      " + "\n      ".join(describe_change(live, desired)))
                continue
            if resting:
                save_stopped(app, text, desired, live, state, rep)
                continue
            if installed[app].get("state") != "RUNNING":
                rep.warnings.append(
                    f"{app}: is {installed[app].get('state')}, not RUNNING; left alone. "
                    "Start it (or update it by hand) and the next run will catch up."
                )
                log(f"{app}: {installed[app].get('state')}, skipped")
                continue
            deploy(app, text, desired, live, state, rep, kind)
        except (MidError, OSError, ValueError, yaml.YAMLError) as e:
            rep.failed.append(app)
            rep.details.append(f"{app}: ERROR {e}")
            log(f"{app}: ERROR {e}")
        finally:
            if not dry:
                save_state(state)

    if nightly:
        rep.standing_new = [s for s in rep.standing if s not in state["standing"]]
        state["standing"] = rep.standing
        save_state(state)


# ---------------------------------------------------------------- email


def send_mail(subject: str, text: str) -> bool:
    try:
        midclt("mail.send", {"subject": subject, "text": text, "to": MAIL_TO}, job=True, timeout=180)
    except MidError as e:
        log(f"WARNING: email failed: {e}")
        return False
    return True


def mail_report(rep: Report, manual: bool) -> bool:
    """False if there was something to say and the email couldn't be sent."""
    if not rep.eventful:
        return True
    if rep.failed:
        subject = "NAS apps: FAILED " + ", ".join(rep.failed)
    elif rep.deployed:
        subject = "NAS apps: updated " + ", ".join(rep.deployed)
    else:
        subject = "NAS apps: needs attention"
    if manual:
        subject += " (manual run)"
    warnings = rep.warnings + rep.standing_new
    body = "\n\n".join(rep.details + [f"WARNING: {w}" for w in warnings] + rep.notes)
    body += f"\n\nLog: {LOG}\nRepo: {REPO} @ {git_head()}\n"
    return send_mail(subject, body)


def git_head() -> str:
    p = subprocess.run(
        # safe.directory: the checkout is root-owned; --dry-run/--status may run as another user.
        ["git", "-c", f"safe.directory={REPO}", "-C", str(REPO), "log", "-1", "--format=%h %s"],
        capture_output=True,
        text=True,
    )
    return p.stdout.strip() or "?"


# ---------------------------------------------------------------- entry points


def need_root() -> None:
    if os.geteuid() != 0:
        sys.exit("run as root (sudo python3 -I .../deploy.py ...)")


def take_lock() -> int:
    if ENV_LOCK_FD in os.environ:  # inherited from --run across the exec
        return int(os.environ[ENV_LOCK_FD])
    STATE_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() > deadline:
                sys.exit("another deploy is running")
            time.sleep(1)
        else:
            return fd


def deploy_running() -> bool:
    try:
        fd = os.open(LOCK, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # also drops the lock
    return False


def run_nightly() -> None:
    need_root()
    fd = take_lock()
    if LOG.exists():
        LOG.replace(LOG.with_suffix(".log.prev"))
    out.open_log()
    log(f"nightly run, repo {REPO}")
    ping(HC_DEPLOY, "start")
    pull = ["git", "-C", str(REPO), "pull", "--ff-only", "-q"]
    try:
        p = subprocess.run(pull, capture_output=True, text=True, timeout=GIT_TIMEOUT)
        error = (p.stderr or p.stdout).strip() or f"exit {p.returncode}" if p.returncode else ""
    except subprocess.TimeoutExpired:
        error = f"timed out after {GIT_TIMEOUT}s"
    env = dict(os.environ)
    if error:
        warning = f"git pull failed, used the current checkout: {error}"
        log(f"WARNING: {warning}")
        env[ENV_GIT_WARNING] = warning
    # Re-exec so tonight's run uses the script we just pulled; the lock goes along.
    os.set_inheritable(fd, True)
    env[ENV_LOCK_FD] = str(fd)
    script = str(Path(__file__).resolve())
    os.execve(sys.executable, [sys.executable, "-I", script, "--reconcile-nightly"], env)


def run_reconcile(only: str | None, manual: bool, nightly: bool) -> int:
    need_root()
    take_lock()
    out.open_log()
    rep = Report()
    if os.environ.get(ENV_GIT_WARNING):
        rep.warnings.append(os.environ[ENV_GIT_WARNING])
    log(f"reconcile {'(manual: ' + only + ')' if only else 'all apps'} at {git_head()}")
    try:
        reconcile(only, dry=False, manual=manual, nightly=nightly, rep=rep)
    except Exception as e:  # noqa: BLE001 -- anything unexpected must still reach the email
        rep.warnings.append(f"run aborted: {type(e).__name__}: {e}")
        log(f"ABORTED: {type(e).__name__}: {e}")
    problems = rep.problems
    if not mail_report(rep, manual):
        problems.append("the email about this run could not be sent")
    for problem in problems:
        log(f"PROBLEM: {problem}")
    updated = f"updated: {', '.join(rep.deployed) or 'none'}"
    out(f"==> RESULT: {'failed' if problems else 'ok'} ({updated})")
    if nightly:
        ping(HC_DEPLOY, "fail" if problems else "", "\n".join([*problems, updated]))
    return 1 if problems else 0


def run_probe() -> int:
    """Test every app and tell Healthchecks.io. A failure is only logged there: the check
    alerts once no probe has succeeded for its grace time, so a blip or restart doesn't."""
    need_root()
    if deploy_running():
        ping(HC_PROBE, body="a deploy is running, so nothing was tested")
        return 0
    failing = wait_probes(always_on(), 60)
    if failing and not deploy_running():
        body = "\n".join(failing.values())
        print(body)
        ping(HC_PROBE, "log", body)
        return 1
    ping(HC_PROBE, body=f"{len(always_on())} probes ok")
    return 0


def status() -> int:
    try:
        lines = LOG.read_text().splitlines()
    except OSError as e:
        print(f"no log: {e}")
        return 1
    print(lines[0] if lines else "(empty log)")
    results = [ln for ln in lines if ln.startswith("==> RESULT")]
    print(results[-1] if results else "no RESULT line: still running, or the run died (see the log)")
    state = load_state()
    for app, f in sorted(state["failed"].items()):
        print(f"held back: {app} -- failed {f.get('when')}: {f.get('reason')}")
    print(f"log: {LOG}")
    return 0 if results and "RESULT: ok" in results[-1] else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true", help="nightly: git pull, then reconcile every app")
    g.add_argument("--dry-run", nargs="?", const="", metavar="APP", help="show what would change")
    g.add_argument("--app", metavar="APP", help="reconcile one app now (retries a held-back config)")
    g.add_argument("--status", action="store_true", help="last run's result")
    g.add_argument("--test-email", action="store_true", help="send a test email")
    g.add_argument("--probe", action="store_true", help="test every app through Traefik")
    g.add_argument("--reconcile-nightly", action="store_true", help=argparse.SUPPRESS)
    g.add_argument("--probe-mcp-inside", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()

    if a.run:
        run_nightly()
    if a.reconcile_nightly:
        return run_reconcile(None, manual=False, nightly=True)
    if a.app:
        return run_reconcile(a.app, manual=True, nightly=False)
    if a.dry_run is not None:
        rep = Report()
        reconcile(a.dry_run or None, dry=True, manual=False, nightly=False, rep=rep)
        for w in rep.warnings:
            out(f"WARNING: {w}")
        return 0
    if a.status:
        return status()
    if a.probe:
        return run_probe()
    if a.probe_mcp_inside:
        problem = probe_mcp_inside()
        print(problem or "ok")
        return 1 if problem else 0
    if a.test_email:
        need_root()
        if not send_mail("NAS apps: test email", f"deploy.py at {REPO} ({git_head()}) can send email.\n"):
            return 1
        print(f"sent to {', '.join(MAIL_TO)}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
