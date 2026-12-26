#!/usr/bin/env python3
"""Fail if a compose service lacks a hardening setting and isn't listed in EXCEPTIONS.

    scripts/check-hardening.py <compose.yaml> ...

Reads what `docker compose config` resolves, so it checks what Docker would run. An
exception that no longer applies fails too, so the list stays true.
"""

from __future__ import annotations

import json
import subprocess
import sys

# (file, service) -> {rule: why it is fine}
EXCEPTIONS = {
    ("apps/docker-proxy/compose.yaml", "docker-proxy"): {
        "docker.sock": "it exists to filter access to the socket",
    },
    ("apps/smfc/compose.yaml", "smfc"): {
        "user": "only root can open /dev/ipmi0; it has no capabilities",
    },
    ("apps/tailscale-nas/compose.yaml", "tailscale-nas"): {
        "user": "root owns its state directory; it has no capabilities",
    },
    ("apps/traefik/compose.yaml", "tailscale-traefik"): {
        "user": "root owns its state directory; it has no capabilities",
    },
}


def problems(svc: dict) -> dict[str, str]:
    """The rules this service breaks: {rule: what's wrong}."""
    bad = {}
    if svc.get("privileged"):
        bad["privileged"] = "is privileged"
    for ns in ("network_mode", "pid", "ipc", "uts", "userns_mode"):
        if svc.get(ns) == "host":
            bad[ns] = f"shares the host's namespace ({ns}: host)"
    if "ALL" not in svc.get("cap_drop", []):
        bad["cap_drop"] = "doesn't drop ALL capabilities"
    if svc.get("cap_add"):
        bad["cap_add"] = f"adds {', '.join(svc['cap_add'])}"
    options = [o.replace("=", ":") for o in svc.get("security_opt", [])]
    if not {"no-new-privileges", "no-new-privileges:true"} & set(options):
        bad["no-new-privileges"] = "doesn't set no-new-privileges"
    if any(o.endswith(":unconfined") for o in options):
        bad["unconfined"] = "turns off seccomp or AppArmor"
    if not svc.get("read_only"):
        bad["read_only"] = "has a writable root filesystem"
    if str(svc.get("user", "0")).split(":")[0] in ("0", "root"):
        bad["user"] = "runs as root, or doesn't say as whom (user)"
    if not svc.get("mem_limit"):
        bad["mem_limit"] = "has no memory limit"
    if not svc.get("pids_limit"):
        bad["pids_limit"] = "has no process limit"
    if not svc.get("logging", {}).get("options", {}).get("max-size"):
        bad["logging"] = "never rotates its log (logging max-size)"
    if any("docker.sock" in str(v.get("source")) for v in svc.get("volumes", [])):
        bad["docker.sock"] = "can control Docker, so the host"
    if any(p.get("host_ip", "0.0.0.0") in ("0.0.0.0", "::") for p in svc.get("ports", [])):  # noqa: S104
        bad["ports"] = "publishes a port on every address of the host"
    return bad


def main(files: list[str]) -> int:
    failures, seen = [], set()
    for file in files:
        cmd = ["docker", "compose", "-f", file, "config", "--format", "json", "--no-env-resolution"]
        config = json.loads(subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=True).stdout)
        for name, svc in config["services"].items():
            seen.add((file, name))
            bad, allowed = problems(svc), EXCEPTIONS.get((file, name), {})
            failures += [
                f"{file}: {name} {what}  [{rule}]" for rule, what in bad.items() if rule not in allowed
            ]
            failures += [
                f"{file}: {name} no longer needs its exception for {r}" for r in allowed if r not in bad
            ]
    failures += [
        f"EXCEPTIONS lists {f}: {s}, which doesn't exist" for f, s in EXCEPTIONS if (f, s) not in seen
    ]
    for failure in failures:
        print(f"  {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1:]))
