# Router auto-update

`autoupdate.py` runs on the OPNsense router as `/usr/local/bin/autoupdate`. It isn't
deployed from here: this is the reviewed copy, and changes are installed by hand.

It installs stable (same-series) OPNsense updates at 04:00, after a boot environment
snapshot, and emails the release notes when an update first appears. Major releases are
only announced. The script's docstring lists its commands.

## How you hear about problems

| Problem | How you hear |
| --- | --- |
| An update failed to install | Monit email, Healthchecks.io at the next hourly check, then an email every 3 days |
| A major release is waiting | Email with the notes, repeated every 2 weeks |
| Update checks fail | Monit email |
| Checks do nothing because another firmware job hangs | Monit email after 6 hours, Healthchecks.io |
| The nightly config backup isn't on the NAS | Monit email, Healthchecks.io (from 03:30; from 09:00 if the NAS can't be reached) |
| cron, the script, the WAN or the mail login is broken | Healthchecks.io |

The Healthchecks.io check is `router-autoupdate`: period 1 hour, grace 4 hours. The
pings carry no versions, hosts or addresses.

## Install or update

From this directory on your computer:

```sh
scp autoupdate.py router:autoupdate.new
```

Then on the router, as root, in the home directory of the user you copied it to:

```sh
cp -p /usr/local/bin/autoupdate /usr/local/bin/autoupdate.bak
install -o root -g wheel -m 755 autoupdate.new /usr/local/bin/autoupdate && rm autoupdate.new
```

The first time, store the Healthchecks.io ping key: run this, paste the key, then press
Enter and Ctrl-D.

```sh
(umask 077; cat > /usr/local/etc/autoupdate-healthchecks-key)
```

Then test it:

```sh
/usr/local/bin/autoupdate check
/usr/local/bin/autoupdate status
```

The second command prints the current status, and the check on Healthchecks.io should turn
green. To go back, copy `autoupdate.bak` over `autoupdate`.

## The rest of the setup, for a rebuild

- `/usr/local/opnsense/service/conf/actions.d/actions_autoupdate.conf` (then
  `service configd restart`):

  ```ini
  [check]
  command:/usr/local/bin/autoupdate check
  parameters:
  type:script
  message:Checking for firmware updates
  description:Auto-update: check (heads-up email)

  [run]
  command:/usr/local/bin/autoupdate run
  parameters:
  type:script
  message:Running firmware auto-update
  description:Auto-update: install
  ```

- `/usr/local/etc/rc.syshook.d/start/99-autoupdate`, mode 755:

  ```sh
  #!/bin/sh
  # finish bookkeeping for an auto-update that rebooted the box
  daemon -f /usr/local/bin/autoupdate resume
  ```

- System → Settings → Cron: `check` hourly at :30, `run` daily at 04:00.
- System → Configuration → Backups: the plugin `os-sftp-backup` sends the encrypted config
  to the NAS every night at 01:00, to
  `sftp://router-backup@10.0.0.21//mnt/tank/home/router-backup`. The script reads these
  settings, and skips its backup check when the backup is turned off there. The NAS user
  `router-backup` needs the group `builtin_users` to reach its home directory, and its SSH
  key starts with `restrict,command="internal-sftp"`, so it can only transfer files.
- Services → Monit: a custom program check that runs `/usr/local/bin/autoupdate status`
  and alerts when its status changes. The script sends its own email with Monit's mail
  server, login and recipients.
