#!/usr/bin/env python3
"""Move the apps' secrets out of environment variables and into files, once, on the NAS.

    sudo python3 -I host/secret-files.py            create the files; changes nothing that is in use
    sudo python3 -I host/secret-files.py --cleanup  after the deploy: delete the env files they replace

The values come from the running containers, so they are exactly what the apps use now.
Prints names and paths, never values. Safe to run again.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

APPS = Path("/mnt/tank/apps")

# app, service, variable, file, owner, group, mode
SECRETS = [
    ("authentik", "server", "AUTHENTIK_SECRET_KEY", "authentik/secrets/secret_key", 3002, 3002, 0o400),
    # Also read by Postgres, which runs as 70:70.
    (
        "authentik",
        "server",
        "AUTHENTIK_POSTGRESQL__PASSWORD",
        "authentik/secrets/postgres_password",
        3002,
        70,
        0o440,
    ),
    (
        "authentik",
        "server",
        "AUTHENTIK_EMAIL__PASSWORD",
        "authentik/secrets/email_password",
        3002,
        3002,
        0o400,
    ),
    ("immich", "immich-server", "DB_PASSWORD", "immich/secrets/db_password", 3010, 3010, 0o400),
    ("traefik", "traefik", "CF_DNS_API_TOKEN", "traefik/secrets/cf_dns_api_token", 3001, 3001, 0o400),
    ("traefik", "traefik", "CF_ZONE_API_TOKEN", "traefik/secrets/cf_zone_api_token", 3001, 3001, 0o400),
    (
        "icloud-mcp",
        "icloud-mcp",
        "ICLOUD_APP_SPECIFIC_PASSWORD",
        "icloud-mcp/icloud-app-password",
        3004,
        3004,
        0o400,
    ),
]
# app, old env file, new one without the secrets (None: nothing else was in it)
ENV_FILES = [
    ("authentik", "authentik/env/.env-authentik", "authentik/env/authentik.env"),
    ("authentik", "authentik/env/.env-postgres", "authentik/env/postgres.env"),
    ("immich", "immich/.env", "immich/immich.env"),
    ("icloud-mcp", "icloud-mcp/.env", "icloud-mcp/icloud.env"),
    ("traefik", "traefik/.env", None),
    ("traefik", "tailscale-traefik/.env", None),
    ("tailscale-nas", "tailscale-nas/.env", None),
    ("minecraft", "minecraft/.env", None),
]
SECRET_VARS = {s[2] for s in SECRETS} | {"POSTGRES_PASSWORD", "MCP_AUTH_TOKEN", "TS_AUTHKEY", "RCON_PASSWORD"}


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout


def containers() -> list[dict]:
    ids = docker("ps", "-aq").split()
    return json.loads(docker("inspect", *ids)) if ids else []


def env_of(container: dict) -> dict[str, str]:
    """Its environment, without authentik's file:// values: those only say where the secret is."""
    pairs = [e.split("=", 1) for e in container["Config"]["Env"] or [] if "=" in e]
    return {k: v for k, v in pairs if not v.startswith("file://")}


def app_of(container: dict) -> str:
    return (container["Config"]["Labels"] or {}).get("com.docker.compose.project", "").removeprefix("ix-")


def write(path: Path, text: str, uid: int, gid: int, mode: int) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chown(tmp, uid, gid)
    os.chmod(tmp, mode)
    tmp.replace(path)
    print(f"wrote   {path}")


def create() -> int:
    env = {}
    for c in containers():
        env[app_of(c), (c["Config"]["Labels"] or {}).get("com.docker.compose.service")] = env_of(c)
    missing = 0
    for app, service, var, file, uid, gid, mode in SECRETS:
        path = APPS / file
        value = env.get((app, service), {}).get(var)
        if value:
            write(path, value, uid, gid, mode)
        elif path.exists():
            print(f"kept    {path} (the container no longer has {var})")
        else:
            print(f"MISSING {path}: {app}/{service} isn't running with {var}")
            missing += 1
    for _, old, new in ENV_FILES:
        if new is None:
            continue
        if not (APPS / old).exists():
            print(f"kept    {APPS / new} ({old} is gone)")
            continue
        lines = (APPS / old).read_text().splitlines(keepends=True)
        keep = [ln for ln in lines if ln.split("=", 1)[0].removeprefix("export ").strip() not in SECRET_VARS]
        write(APPS / new, "".join(keep), 0, 0, 0o600)
    return 1 if missing else 0


def cleanup() -> int:
    running: dict[str, set[str]] = {}  # app -> the secrets its containers still have in their environment
    for c in containers():
        running.setdefault(app_of(c), set()).update(SECRET_VARS & set(env_of(c)))
    kept = 0
    for app, old, new in ENV_FILES:
        path = APPS / old
        if not path.exists():
            continue
        if app not in running:
            why = f"{app} has no containers, so there is no telling what it uses"
        elif running[app]:
            why = f"{app} still uses {', '.join(sorted(running[app]))}"
        elif new is not None and not (APPS / new).exists():
            why = f"{new} doesn't exist"
        else:
            path.unlink()
            print(f"deleted {path}")
            continue
        print(f"kept    {path}: {why}")
        kept += 1
    return 1 if kept else 0


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("run as root")
    if sys.argv[1:] not in ([], ["--cleanup"]):
        sys.exit(__doc__)
    sys.exit(cleanup() if sys.argv[1:] else create())
