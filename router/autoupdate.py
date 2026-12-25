#!/usr/local/bin/python3
"""Nightly OPNsense auto-update with release-notes and Monit email reporting.

Installs stable (same-series, never major) updates after taking a ZFS boot
environment snapshot.

Three ways to hear from it:
  * When a new update (or a major release) first shows up, this script emails
    its release notes directly, using Monit's SMTP settings from config.xml. It
    sends a reminder while a failed update or a major release is left waiting.
  * `status` prints a one-line summary of outcomes (installed, failed, check or
    mail errors) for a Monit "changed status" test. The exit code moves to a new
    value whenever the summary text changes, so every change emails exactly once.
  * The hourly check reports to Healthchecks.io, which alerts when a report says
    "failed" or none comes: cron, this script, the WAN or the mail login is broken.
    Once a day it also makes sure that the nightly config backup reached the NAS.
    The project's ping key is in HC_KEY_FILE; without that file nothing is sent.

  autoupdate check       hourly cron job: record pending updates, email notes
  autoupdate run         4am cron job: check, snapshot, install
  autoupdate resume      boot hook: finish bookkeeping after an update reboot
  autoupdate status      Monit program check (also the default)
  autoupdate test        toggle a test line in status, to test Monit email
  autoupdate notes-test  email the installed version's notes, to test that path
"""

# Every subprocess call below runs a fixed absolute path with constant
# arguments (or names read back from root's own `bectl list`) and no shell,
# so S603 does not apply; it is suppressed per call.

import contextlib
import http.client
import json
import os
import re
import smtplib
import ssl
import stat
import subprocess
import sys
import time
import urllib.request
import zlib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

KEEP_SNAPSHOTS = 3
BOOT_GRACE = 15 * 60  # hold the last status this soon after boot
STUCK_AFTER = 2 * 3600  # re-check an "installing" phase that never settled
CHECK_TIMEOUT = 15 * 60  # a stock firmware check takes a minute or two
STALE_AFTER = 6 * 3600  # say so when no hourly check has succeeded for this long
REMIND_FAILED = 3 * 86400  # repeat the email about a failed update this often
REMIND_MAJOR = 14 * 86400  # and the one about a major release
BACKUP_DONE = 9000  # the 01:00 backup starts up to an hour late: look 2.5 h later
BACKUP_PATIENCE = 8 * 3600  # report an unreachable NAS this long after 01:00
MAX_CODE = 250  # Monit status codes cycle through 1..MAX_CODE; 0 means all clear

STATE = Path("/var/db/autoupdate.json")
STATUS = Path("/var/db/autoupdate-status.json")  # last summary + exit code
# Fixed location written (as root) by OPNsense's own check.sh; read_root_file()
# refuses it unless it is a regular root-owned file that others can't write.
CHECK_JSON = Path("/tmp/pkg_upgrade.json")  # noqa: S108
CONFIG_XML = Path("/conf/config.xml")
CHANGELOG = Path("/usr/local/opnsense/changelog")
CORE_VERSION = Path("/usr/local/opnsense/version/core")
LAUNCHER = "/usr/local/opnsense/scripts/firmware/launcher.sh"
RC_FIRMWARE = "/usr/local/etc/rc.firmware"
BECTL = "/sbin/bectl"
SYSCTL = "/sbin/sysctl"
SFTP = "/usr/local/bin/sftp"
BACKUPS = Path("/conf/backup")  # config history; os-sftp-backup copies the newest one
BACKUP_KEY = BACKUPS / "sftp/identity"  # written by os-sftp-backup
HC_KEY_FILE = Path("/usr/local/etc/autoupdate-healthchecks-key")
HC_CHECK = "router-autoupdate"
BUSY = "another firmware job is running"
SNAP_PREFIX = "autoupdate-"
VERSION_OK = re.compile(r"[0-9A-Za-z._-]+")
BASE_VERSION = re.compile(r"\d+\.\d+(?:\.\d+)?")  # 26.7.10p1 / 26.7.10_1 -> 26.7.10

State = dict[str, Any]
Summary = dict[str, Any]


def stamp(ts: float) -> str:
    """Format a timestamp as local YYYY-MM-DD HH:MM."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def load_json(path: Path) -> dict[str, Any]:
    """Return a JSON object from path, or an empty one if missing or unreadable."""
    try:
        with path.open() as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_json(path: Path, data: dict[str, Any]) -> None:
    """Write a JSON object atomically."""
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)


def load_state() -> State:
    """Return the saved state, upgrading the pre-`outcome` format if needed."""
    state = load_json(STATE)
    if "outcome" not in state:
        what = state.get("core") or f"{state.get('count', 0)} package(s)"
        if state.get("phase") == "installed" and "installed_at" in state:
            state["outcome"] = {
                "result": "installed",
                "at": state["installed_at"],
                "what": what,
                "version": state.get("version"),
            }
        elif state.get("phase") == "failed" and "failed_at" in state:
            state["outcome"] = {
                "result": "failed",
                "at": state["failed_at"],
                "what": what,
                "why": state.get("why"),
            }
    for old in ("installed_at", "failed_at"):
        state.pop(old, None)
    return state


def read_root_file(path: Path, *, newer_than: float = 0) -> str | None:
    """Read a file only if it is root-owned, not group/other-writable, no symlink.

    A file last written before `newer_than` counts as missing.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            st = os.fstat(f.fileno())
            if st.st_uid != 0 or st.st_mode & 0o022 or st.st_mtime < newer_than:
                return None
            return f.read()
    except (OSError, ValueError):
        return None


def check_updates() -> Summary | str:
    """Run the stock firmware check; return a summary dict, or an error string."""
    started = time.time()
    try:
        subprocess.run(  # noqa: S603
            [LAUNCHER, "check"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,  # outcome is judged from the JSON it writes
            timeout=CHECK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return f"update check hung for {CHECK_TIMEOUT // 60} minutes"
    # While another firmware job (such as a check in the web UI) holds its lock, the
    # launcher does nothing and reports no error. The file is then an earlier check's.
    if CHECK_JSON.exists() and CHECK_JSON.lstat().st_mtime < started - 2:
        return BUSY
    raw = read_root_file(CHECK_JSON, newer_than=started - 2)
    try:
        data = json.loads(raw) if raw is not None else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return "update check produced no usable result"
    if data.get("connection") != "ok" or data.get("repository") != "ok":
        return (
            f"update check failed: connection={data.get('connection')} "
            f"repository={data.get('repository')}"
        )

    changes, core, target = [], None, None
    reboot = data.get("needs_reboot") == "1"
    for p in data.get("upgrade_packages", []) + data.get("downgrade_packages", []):
        old, new = p.get("current_version"), p.get("new_version")
        changes.append(f"{p['name']} {old}->{new}")
        if p["name"] == data.get("product_target"):
            core, target = f"{old} -> {new}", new
        if p["name"] in ("kernel", "base"):
            reboot = True
    changes += [
        f"+{p['name']} {p.get('version')}" for p in data.get("new_packages", [])
    ]
    changes += [f"-{p['name']}" for p in data.get("remove_packages", [])]
    changes += [f"={p['name']}" for p in data.get("reinstall_packages", [])]
    changes.sort()

    return {
        "changes": changes,
        "fp": f"{zlib.crc32('\n'.join(changes).encode()):08x}",
        "core": core,
        "target": target,
        "reboot": reboot,
        "major": data.get("upgrade_major_version") or "",
        "version": data.get("product_version"),
    }


def describe(s: Summary) -> str:
    """Name an update: its core version change, else its (few) package changes."""
    if s["core"]:
        return s["core"]
    if len(s["changes"]) <= 3:  # noqa: PLR2004
        return ", ".join(s["changes"])
    return f"{len(s['changes'])} packages"


def pending_what(state: State) -> str:
    """Name the pending/installing update recorded in state."""
    return (
        state.get("what") or state.get("core") or f"{state.get('count', 0)} package(s)"
    )


def finalize(state: State, s: Summary) -> None:
    """Settle an 'installing' phase from a fresh check result."""
    what = pending_what(state)
    if not s["changes"]:
        state["phase"] = "installed"
        state["outcome"] = {
            "result": "installed",
            "at": time.time(),
            "what": what,
            "version": s["version"],
        }
    elif s["fp"] == state.get("fp"):
        state["phase"] = "failed"
        state["outcome"] = {
            "result": "failed",
            "at": time.time(),
            "what": what,
            "why": None,
        }
    else:
        state["phase"] = "idle"  # partially applied; treat what's left as new


# --- release-notes email -----------------------------------------------------


def mail_settings() -> dict[str, Any]:
    """Read Monit's SMTP server, login and enabled alert recipients."""
    root = ET.parse(CONFIG_XML).getroot()  # noqa: S314 (root's own config file)
    general = root.find("OPNsense/monit/general")
    if general is None or not general.findtext("mailserver"):
        msg = "no Monit mail server configured"
        raise ValueError(msg)
    recipients, sender = [], ""
    for alert in root.findall("OPNsense/monit/alert"):
        if alert.findtext("enabled") != "1" or not alert.findtext("recipient"):
            continue
        recipients.append(alert.findtext("recipient"))
        for line in (alert.findtext("format") or "").splitlines():
            key, _, value = line.partition(":")
            if key.strip().lower() == "from" and value.strip() and not sender:
                sender = value.strip()
    if not recipients:
        msg = "no enabled Monit alert recipient"
        raise ValueError(msg)
    hostname = root.findtext("system/hostname") or "opnsense"
    domain = root.findtext("system/domain") or ""
    return {
        "server": general.findtext("mailserver"),
        "port": int(general.findtext("port") or 25),
        "username": general.findtext("username") or "",
        "password": general.findtext("password") or "",
        "ssl": general.findtext("ssl") == "1",
        "verify": general.findtext("sslverify") != "0",
        "recipients": recipients,
        "sender": sender or general.findtext("username") or f"root@{hostname}",
        "host": f"{hostname}.{domain}" if domain else hostname,
        "hostname": hostname,
    }


def send_mail(subject: str, body: str) -> None:
    """Send a plain-text email the way Monit would; raises on failure."""
    cfg = mail_settings()
    msg = EmailMessage()
    msg["Subject"] = f"[{cfg['hostname']}] {subject}"
    msg["From"] = cfg["sender"]
    msg["To"] = ", ".join(cfg["recipients"])
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["host"])
    msg.set_content(body)

    ctx = ssl.create_default_context()
    if not cfg["verify"]:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if cfg["ssl"] and cfg["port"] == 465:  # noqa: PLR2004 (implicit-TLS port)
        smtp = smtplib.SMTP_SSL(cfg["server"], cfg["port"], context=ctx, timeout=60)
    else:
        smtp = smtplib.SMTP(cfg["server"], cfg["port"], timeout=60)
    with smtp:
        if cfg["ssl"] and cfg["port"] != 465:  # noqa: PLR2004
            smtp.starttls(context=ctx)
        if cfg["username"] and cfg["password"]:
            smtp.login(cfg["username"], cfg["password"])
        smtp.send_message(msg)


def fetch_changelog() -> None:
    """Refresh the signed changelog bundle from the mirror (best effort)."""
    with contextlib.suppress(subprocess.TimeoutExpired):
        subprocess.run(  # noqa: S603
            [LAUNCHER, "-u", "changelog", "fetch"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=CHECK_TIMEOUT,
        )


def notes_text(version: str) -> str | None:
    """Return the changelog text for exactly this version, if published.

    The signed changelog bundle unpacks with its builder's uid (not root), so
    instead of ownership this checks that nothing on the path is a symlink or
    group/other-writable, and that the parent directory is root's.
    """
    if not VERSION_OK.fullmatch(version):
        return None
    try:
        parent, folder = CHANGELOG.parent.lstat(), CHANGELOG.lstat()
        if parent.st_uid != 0 or (parent.st_mode | folder.st_mode) & 0o022:
            return None
        if not stat.S_ISDIR(folder.st_mode):
            return None
        fd = os.open(CHANGELOG / f"{version}.txt", os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022:
                return None
            text = f.read()
    except (OSError, ValueError):
        return None
    return text.strip() or None


def release_notes(target: str | None, current: str | None) -> tuple[str, str] | None:
    """Return (version, notes) for an update target, falling back for hotfixes.

    Hotfix releases (26.7.10p1, 26.7.10_1) usually have no notes of their own.
    Use their base release's notes only if that base isn't already installed,
    since those notes went out with the base release's own email.
    """
    if not target:
        return None
    text = notes_text(target)
    if text:
        return target, text
    base = BASE_VERSION.match(target)
    have = BASE_VERSION.match(current or "")
    if base and base[0] != target and (not have or have[0] != base[0]):
        text = notes_text(base[0])
        if text:
            return base[0], text
    return None


def section(title: str, body: str) -> str:
    """Format a titled plain-text section."""
    return f"{title}\n{'=' * len(title)}\n{body}\n"


def update_email(s: Summary, *, installing_now: bool) -> tuple[str, str]:
    """Build the subject and body for an 'update available' email."""
    what = describe(s)
    reboot = "reboot required" if s["reboot"] else "no reboot needed"
    when = (
        "Installing now (04:00 run)"
        if installing_now
        else "Auto-installs at the next 04:00 run"
    )
    parts = [
        (
            f"Update available: {what} ({len(s['changes'])} package(s), {reboot}).\n"
            f"{when}, after taking a boot environment snapshot.\n"
            "You'll get a Monit email when it has installed (or failed).\n"
        ),
    ]
    notes = release_notes(s["target"], s["version"])
    if notes:
        parts.append(section(f"Release notes for {notes[0]}", notes[1]))
    elif s["target"]:
        parts.append(
            f"No separate release notes were published for {s['target']} "
            "(hotfix release); see the package changes below.\n",
        )
    else:
        parts.append(
            "Package-only update (OPNsense core unchanged), so there are no "
            "release notes; see the package changes below.\n",
        )
    parts.append(section("Package changes", "\n".join(s["changes"])))
    return f"Update available: {what}", "\n".join(parts)


def major_email(major: str) -> tuple[str, str]:
    """Build the subject and body for a 'major release available' email."""
    parts = [
        (
            f"OPNsense {major} is available. Major upgrades are never auto-installed:\n"
            "install it by hand from System > Firmware once you've read the notes\n"
            "(take a snapshot first in System > Snapshots).\n"
        ),
    ]
    text = notes_text(major)
    if text:
        parts.append(section(f"Release notes for {major}", text))
    else:
        parts.append(f"Release notes for {major} weren't in the changelog bundle.\n")
    return f"Major upgrade available: {major}", "\n".join(parts)


def failed_email(state: State) -> tuple[str, str]:
    """Build the reminder that a failed update is still waiting for a human."""
    o = state["outcome"]
    why = f" ({o['why']})" if o.get("why") else ""
    return (
        f"Reminder: update still not installed: {o['what']}",
        (
            f"The auto-update to {o['what']} failed {stamp(o['at'])}{why}.\n"
            "It isn't retried until a newer update comes out, so this router is\n"
            "missing updates. Install it by hand from System > Firmware.\n"
            "If a snapshot was taken before the attempt, it's in System > Snapshots.\n"
        ),
    )


def send_notices(state: State, s: Summary, *, installing_now: bool = False) -> None:
    """Email release notes for anything new; retried hourly until it succeeds.

    What waits for a human is repeated: failed updates and major releases.
    """
    now = time.time()
    due = []
    if state.get("phase") == "pending" and state.get("notified_fp") != state["fp"]:
        due.append(("notified_fp", state["fp"]))
    if s["major"] and (
        state.get("notified_major") != s["major"]
        or now - state.get("notified_major_at", 0) > REMIND_MAJOR
    ):
        due.append(("notified_major", s["major"]))
    if state.get("phase") == "failed" and state.get("outcome"):
        # Monit reports the failure itself, so the first reminder comes later.
        last = max(state["outcome"]["at"], state.get("reminded_failed_at", 0))
        if now - last > REMIND_FAILED:
            due.append(("reminded_failed_at", now))
    if not due:
        state.pop("mail_error", None)  # nothing left to send
        return
    fetch_changelog()  # so the notes for a just-published release are present
    for key, value in due:
        if key == "notified_fp":
            email = update_email(s, installing_now=installing_now)
        elif key == "notified_major":
            email = major_email(value)
        else:
            email = failed_email(state)
        try:
            send_mail(*email)
        except (OSError, smtplib.SMTPException, ET.ParseError, ValueError) as e:
            state["mail_error"] = f"{type(e).__name__}: {e}"
            return
        state[key] = value
        if key == "notified_major":
            state["notified_major_at"] = now
    state.pop("mail_error", None)


# --- update flow -------------------------------------------------------------


def refresh(state: State, *, installing_now: bool = False) -> Summary | None:
    """Check for updates, fold the result into state, send notes; return summary."""
    s = check_updates()
    if isinstance(s, str):
        if s != BUSY:  # normal for a while; `checked_at` shows it if it lasts
            state["error"] = s
        return None
    state.pop("error", None)
    state["checked_at"] = time.time()
    state["major"] = s["major"]

    if state.get("phase") == "installing":
        finalize(state, s)
    phase = state.get("phase", "idle")

    if not s["changes"]:
        if phase in ("pending", "failed"):
            state["phase"] = "idle"  # resolved elsewhere, e.g. updated by hand
        if (state.get("outcome") or {}).get("result") == "failed":
            state.pop("outcome")  # nothing is left to install: status goes all-clear
    elif phase == "failed" and s["fp"] == state.get("fp"):
        pass  # don't retry a failed update; wait for a human
    else:
        state.update(
            phase="pending",
            fp=s["fp"],
            core=s["core"],
            what=describe(s),
            count=len(s["changes"]),
            reboot=s["reboot"],
        )
    send_notices(state, s, installing_now=installing_now)
    return s


def snapshot() -> bool:
    """Create a boot environment and prune ours beyond KEEP_SNAPSHOTS."""
    name = SNAP_PREFIX + time.strftime("%Y%m%d-%H%M")
    created = subprocess.run([BECTL, "create", name], check=False)  # noqa: S603
    if created.returncode != 0:
        return False
    out = subprocess.run(  # noqa: S603
        [BECTL, "list", "-H"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    ours = sorted(
        line.split("\t")[0]
        for line in out.splitlines()
        if line.startswith(SNAP_PREFIX) and line.split("\t")[1] == "-"
    )
    for old in ours[:-KEEP_SNAPSHOTS]:
        subprocess.run([BECTL, "destroy", "-o", old], check=False)  # noqa: S603
    return True


# --- config backup -----------------------------------------------------------


def backup_url() -> str | None:
    """Return where os-sftp-backup sends the config, or None if it's turned off."""
    root = ET.parse(CONFIG_XML).getroot()  # noqa: S314 (root's own config file)
    if root.findtext("system/backup/sftp/enabled") != "1":
        return None
    return root.findtext("system/backup/sftp/url") or ""


def remote_backups(url: str) -> dict[float, int]:
    """List the backups on the server: when each config was saved -> file size."""
    if not url.startswith("sftp://"):
        msg = "its URL isn't sftp://"
        raise ValueError(msg)
    options = ["ConnectTimeout=20", "StrictHostKeyChecking=accept-new"]
    out = subprocess.run(  # noqa: S603
        [SFTP, "-b", "-", *(f"-o{o}" for o in options), "-i", str(BACKUP_KEY), url],
        input="ls -ln\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    ).stdout
    # -rw-------    ? 3005  3005    142093 Dec 25 15:46 config-1798235213.5407.xml
    line = re.compile(r"-\S+(?:\s+\S+){3}\s+(\d+)\s.*-(\d+(?:\.\d+)?)\.xml")
    return {float(m[2]): int(m[1]) for m in map(line.fullmatch, out.splitlines()) if m}


def check_backup(state: State) -> None:
    """Make sure the last nightly backup is on the server; retried until it is.

    Looks at the server itself, because the plugin only logs its errors, and logs
    nothing at all when it doesn't run.
    """
    now = time.time()
    day = time.localtime(now - BACKUP_DONE - 3600)
    due = time.mktime((*day[:3], 1, 0, 0, 0, 0, -1))  # 01:00
    try:
        url = backup_url()
        if url is None:
            state.pop("backup_error", None)
            return
        if state.get("backup_ok", 0) >= due:
            return
        # The backup copies the newest config, unless the server has it already.
        saved = {float(p.stem[7:]): p for p in BACKUPS.glob("config-[0-9]*.xml")}
        want = max((ts for ts in saved if ts < due), default=0)
        there = remote_backups(url)
        newest = max(there, default=-1)
        if newest < want:
            state["backup_error"] = "the newest config isn't on the NAS"
        elif newest in saved and there[newest] < saved[newest].stat().st_size:
            state["backup_error"] = "the newest file on the NAS is incomplete"
        else:
            state["backup_ok"] = due
            state.pop("backup_error", None)
    except (OSError, subprocess.SubprocessError, ET.ParseError, ValueError) as e:
        if now - due > BACKUP_PATIENCE:
            why = type(e).__name__
            state["backup_error"] = f"can't list the files on the NAS ({why})"


# --- Healthchecks.io ---------------------------------------------------------


def check_in(action: str, body: str) -> None:
    """Report to Healthchecks.io: action "" = all well, "/fail", or "/log" (a note).

    Never raises: if a report can't be sent, its absence raises the alert. `body`
    leaves the router, so it holds no versions, hosts or addresses.
    """
    key = read_root_file(HC_KEY_FILE)
    if not key:
        return
    url = f"https://hc-ping.com/{key.strip()}/{HC_CHECK}{action}"
    for _ in range(3):
        with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
            urllib.request.urlopen(url, data=body.encode(), timeout=10).close()  # noqa: S310
            return
        time.sleep(5)


def report(state: State, *, checked: bool) -> None:
    """Tell Healthchecks.io how the hourly check went."""
    if state.get("phase") == "failed":
        check_in("/fail", "An update failed to install and waits for you.")
    elif state.get("backup_error"):
        check_in("/fail", "The nightly config backup isn't on the NAS.")
    elif not checked:
        check_in("/log", "The update check didn't work.")
    elif state.get("mail_error"):
        check_in("/log", "The release-notes email can't be sent.")
    else:
        check_in("", "ok")


def cmd_check() -> None:
    """Hourly: record what's pending, email its release notes, check in."""
    state = load_state()
    if (
        state.get("phase") == "installing"
        and time.time() - state.get("started", 0) < STUCK_AFTER
    ):
        return  # run/resume own the state until the install settles
    # Also settles an install that run/resume never finished.
    checked = refresh(state) is not None
    check_backup(state)
    save_json(STATE, state)
    report(state, checked=checked)


def cmd_run() -> None:
    """Nightly: snapshot and install whatever stable update is pending."""
    state = load_state()
    refresh(state, installing_now=True)
    if state.get("phase") != "pending":
        save_json(STATE, state)
        return

    if not snapshot():
        state["phase"] = "failed"
        state["outcome"] = {
            "result": "failed",
            "at": time.time(),
            "what": pending_what(state),
            "why": "boot environment snapshot failed",
        }
        save_json(STATE, state)
        return
    state.update(phase="installing", started=time.time())
    save_json(STATE, state)
    # Reboots the box itself when kernel/base changed; success is judged by
    # re-checking below (or by `resume` after the reboot), not by exit code.
    subprocess.run([RC_FIRMWARE], check=False)  # noqa: S603

    s = check_updates()
    if not isinstance(s, str):
        finalize(state, s)
    save_json(STATE, state)


def cmd_resume() -> None:
    """At boot: settle an install that rebooted the box."""
    state = load_state()
    if state.get("phase") != "installing":
        return
    time.sleep(120)  # let WAN and tailscale come up
    for _ in range(3):
        s = check_updates()
        if not isinstance(s, str):
            finalize(state, s)
            save_json(STATE, state)
            return
        time.sleep(300)


# --- Monit status ------------------------------------------------------------


def uptime() -> float:
    """Seconds since boot."""
    out = subprocess.run(  # noqa: S603
        [SYSCTL, "-n", "kern.boottime"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return time.time() - int(out.split("sec = ")[1].split(",")[0])


def status_lines(state: State) -> list[str]:
    """Build the human-readable summary lines for the current state.

    Pending updates and major releases are announced by the release-notes
    email instead, so they don't appear here.
    """
    lines = []
    if state.get("test"):
        lines.append(
            "TEST: Monit email delivery works. Run 'autoupdate test' again to clear.",
        )
    if state.get("error"):
        lines.append(f"Update check failing: {state['error']}.")
    checked = state.get("checked_at")
    if checked and time.time() - checked > STALE_AFTER:
        lines.append(f"No successful update check since {stamp(checked)}.")
    if state.get("mail_error"):
        lines.append(f"Release-notes email failing: {state['mail_error']}.")
    if state.get("backup_error"):
        lines.append(f"Config backup failing: {state['backup_error']}.")
    o = state.get("outcome") or {}
    if o.get("result") == "installed":
        lines.append(
            f"Auto-update installed {stamp(o['at'])}: {o['what']}; "
            f"now running {o.get('version')}.",
        )
    elif o.get("result") == "failed":
        why = f" ({o['why']})" if o.get("why") else ""
        lines.append(
            f"Auto-update to {o['what']} FAILED {stamp(o['at'])}{why}. "
            "Not retrying; check System > Firmware. "
            "Pre-update snapshot is in System > Snapshots.",
        )
    return lines


def cmd_status() -> int:
    """Monit check: print the summary; the exit code changes whenever it does.

    Codes step through 1..MAX_CODE, one step per new summary, so consecutive
    summaries never share a code (a hash could collide and skip an email).
    """
    # stdout is this command's interface: Monit puts it in the alert email.
    prev = load_json(STATUS)
    prev_msg, prev_code = prev.get("msg"), prev.get("code")
    if not isinstance(prev_code, int) or not 0 <= prev_code <= MAX_CODE:
        prev_code = 0

    if uptime() < BOOT_GRACE:
        # Hold the last result so a reboot alone doesn't trigger an email.
        print(prev_msg or f"Booting; status held for {BOOT_GRACE // 60} minutes.")  # noqa: T201
        return prev_code

    lines = status_lines(load_state())
    msg = " ".join(lines) if lines else "No updates pending."
    if msg == prev_msg:
        code = prev_code
    else:
        code = prev_code % MAX_CODE + 1 if lines else 0
        # A manual run without root can't save; Monit's own run will record it.
        with contextlib.suppress(OSError):
            save_json(STATUS, {"msg": msg, "code": code})
    print(msg)  # noqa: T201
    return code


def cmd_test() -> None:
    """Toggle a test line in status, which makes Monit send an email."""
    state = load_state()
    state["test"] = not state.get("test")
    save_json(STATE, state)
    action = "set" if state["test"] else "cleared"
    print(f"Test line {action}; Monit should email within a few minutes.")  # noqa: T201


def cmd_notes_test() -> None:
    """Send a release-notes email for the installed version, as a test."""
    try:
        version = json.loads(CORE_VERSION.read_text())["CORE_VERSION"]
    except (OSError, ValueError, KeyError):
        version = "unknown"
    fetch_changelog()
    text = notes_text(version) or f"(no changelog text found for {version})"
    send_mail(
        f"TEST release notes: {version}",
        "TEST: this is what a release-notes email looks like. Nothing is pending.\n\n"
        + section(f"Release notes for {version}", text),
    )
    print(f"Sent a test release-notes email for {version}.")  # noqa: T201


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "check":
        cmd_check()
    elif cmd == "run":
        cmd_run()
    elif cmd == "resume":
        cmd_resume()
    elif cmd == "test":
        cmd_test()
    elif cmd == "notes-test":
        cmd_notes_test()
    elif cmd == "status":
        sys.exit(cmd_status())
    else:
        sys.exit(__doc__)
